from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from command_docs.user_characters import CHARACTERS_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from data.user_characters.models import UserCharacter
from domain.classicrank.errors import ClassicRankError
from domain.classicrank.models import (
    ClassicRankBatchLookupResult,
    ClassicRankCharacter,
    ClassicRankLookupResult,
    ClassicRankLookupSource,
)
from domain.server_config.constants import EmbedColor
from domain.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from domain.user_characters.models import FoundCharacterRegistration, MissingCharacterRegistration
from handlers.common import (
    get_command_metric_outcome,
    get_mention_metric_command,
    is_mention_command_succeeded,
)
from handlers.user_characters.mention import handle_mention_characters, handle_mention_who
from services.context import GuildContext
from services.user_characters.parser import ParsedUserCharactersMentionCommand
from services.user_characters.types import (
    CharacterOwnerLookupResult,
    RemoveUserCharacterResult,
    ServerCharacterEntry,
    ServerCharactersSnapshot,
    UserCharactersSnapshot,
)
from utils.constants import GENERIC_ERROR, GUILD_ONLY_ERROR
from views.roster import CharacterRosterView
from views.user_characters.character_view import CharacterView
from views.user_characters.confirm_view import CharacterRegisterConfirmView
from views.user_characters.formatting import (
    format_character_removed_message,
    format_classicrank_error_message,
    format_user_characters_error_message,
)
from views.user_characters.list_view import ServerCharactersListView


def _make_context(*, in_guild: bool = True, actor_id: int = 222) -> MagicMock:
    context = MagicMock()
    context.author = MagicMock(spec=discord.Member)
    context.author.id = actor_id
    context.author.display_name = "Alice"
    context.author.display_avatar = MagicMock()
    context.author.display_avatar.url = "https://cdn.discordapp.com/avatars/222/abc.png"
    if in_guild:
        context.guild = MagicMock(spec=discord.Guild)
        context.guild.id = 111
    else:
        context.guild = None
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


async def test_handle_mention_characters_dm_usage_and_parse_errors():
    bot = MagicMock()
    dm_context = _make_context(in_guild=False)
    await handle_mention_characters(bot=bot, context=dm_context, args="list")
    dm_context.reply.assert_awaited_once()
    assert dm_context.reply.await_args.args == (GUILD_ONLY_ERROR,)
    assert get_command_metric_outcome(target=dm_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=dm_context) is False

    # Empty args displays usage but does NOT mark succeeded (allows message edit replay)
    empty_context = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.reply_mention_usage", new=AsyncMock(return_value=MagicMock())
    ) as mock_u:
        await handle_mention_characters(bot=bot, context=empty_context, args=None)
    mock_u.assert_awaited_once_with(
        bot=bot,
        context=empty_context,
        doc=CHARACTERS_COMMAND_DOCS,
        command_path="characters",
    )
    assert get_mention_metric_command(context=empty_context) == "characters.help"
    assert is_mention_command_succeeded(context=empty_context) is False

    # Explicit "help" marks succeeded when reply delivers
    help_context = _make_context(in_guild=True)
    with patch("handlers.user_characters.mention.reply_mention_usage", new=AsyncMock(return_value=MagicMock())):
        await handle_mention_characters(bot=bot, context=help_context, args="help")
    assert get_mention_metric_command(context=help_context) == "characters.help"
    assert is_mention_command_succeeded(context=help_context) is True

    # Failed usage delivery sets MetricOutcome.ERROR for both empty args and explicit "help"
    for raw_help_args in (None, "help"):
        failed_help_context = _make_context(in_guild=True)
        with patch("handlers.user_characters.mention.reply_mention_usage", new=AsyncMock(return_value=None)):
            await handle_mention_characters(bot=bot, context=failed_help_context, args=raw_help_args)
        assert get_command_metric_outcome(target=failed_help_context) is MetricOutcome.ERROR
        assert is_mention_command_succeeded(context=failed_help_context) is False

    # Known-action parse failure sets custom metric command and REJECTED outcome
    bad_add_context = _make_context(in_guild=True)
    await handle_mention_characters(bot=bot, context=bad_add_context, args="add")
    assert get_mention_metric_command(context=bad_add_context) == "characters.add"
    assert get_command_metric_outcome(target=bad_add_context) is MetricOutcome.REJECTED
    assert bad_add_context.reply.await_args.args == (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="add")),
    )

    # Unknown-action parse failure omits custom metric command and sets REJECTED
    unknown_context = _make_context(in_guild=True)
    await handle_mention_characters(bot=bot, context=unknown_context, args="edit Hero")
    assert get_mention_metric_command(context=unknown_context) is None
    assert get_command_metric_outcome(target=unknown_context) is MetricOutcome.REJECTED
    assert unknown_context.reply.await_args.args == (
        format_user_characters_error_message(
            error=UserCharactersError.parse(
                code=UserCharactersErrorCode.PARSE_UNKNOWN_ACTION,
                action="edit",
                token="edit",
            )
        ),
    )


async def test_handle_mention_characters_add_remove_and_list():
    bot = MagicMock()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # Add sends CharacterRegisterConfirmView for both FOUND and NOT_FOUND and marks succeeded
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
    prepared_not_found = MissingCharacterRegistration(character_name="Dark Knight")
    for raw_args, expected_raw_name, prepared in (
        ("add  asianeu ", "asianeu", prepared_found),
        ("add  Dark   Knight ", "Dark Knight", prepared_not_found),
    ):
        add_context = _make_context(in_guild=True, actor_id=222)
        with (
            patch(
                "handlers.user_characters.mention.prepare_add_user_character",
                new=AsyncMock(return_value=prepared),
            ) as mock_prepare,
            patch(
                "handlers.user_characters.mention.get_embed_color",
                new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
            ) as mock_color,
        ):
            await handle_mention_characters(bot=bot, context=add_context, args=raw_args)

        assert get_mention_metric_command(context=add_context) == "characters.add"
        assert is_mention_command_succeeded(context=add_context) is True
        assert mock_prepare.await_args is not None
        assert mock_prepare.await_args.kwargs["user"] is add_context.author
        assert mock_prepare.await_args.kwargs["raw_name"] == expected_raw_name
        assert isinstance(mock_prepare.await_args.kwargs["ctx"], GuildContext)
        mock_color.assert_awaited_once_with(guild_id=111)
        assert add_context.reply.await_args.args == ()
        assert "embed" not in add_context.reply.await_args.kwargs
        sent_view = add_context.reply.await_args.kwargs["view"]
        assert isinstance(sent_view, CharacterRegisterConfirmView)
        assert sent_view.prepared is prepared
        assert sent_view.author_id == 222
        assert sent_view.embed_color == EmbedColor.GOLD.hex_value
        assert sent_view.message is add_context.reply.return_value
        sent_view.stop()

    # Add delivery failure stops view, sets ERROR, and leaves succeeded False
    failed_add_context = _make_context(in_guild=True, actor_id=222)
    failed_add_context.reply = AsyncMock(return_value=None)
    with (
        patch(
            "handlers.user_characters.mention.prepare_add_user_character",
            new=AsyncMock(return_value=prepared_found),
        ),
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=failed_add_context, args="add Asianeu")
    assert get_command_metric_outcome(target=failed_add_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=failed_add_context) is False
    failed_sent_view = failed_add_context.reply.await_args.kwargs["view"]
    assert isinstance(failed_sent_view, CharacterRegisterConfirmView)
    assert failed_sent_view.is_finished() is True

    # Add domain rejections set REJECTED and leave succeeded False
    for domain_err, raw_name in (
        (UserCharactersError.already_exists(name="Dark Knight"), "Dark Knight"),
        (UserCharactersError.capacity_reached(max_characters=10, current_count=10), "Eleventh"),
        (UserCharactersError.already_registered_by_other(name="TakenHero"), "TakenHero"),
    ):
        reject_context = _make_context(in_guild=True, actor_id=222)
        with patch(
            "handlers.user_characters.mention.prepare_add_user_character",
            new=AsyncMock(side_effect=domain_err),
        ):
            await handle_mention_characters(bot=bot, context=reject_context, args=f"add {raw_name}")
        assert get_command_metric_outcome(target=reject_context) is MetricOutcome.REJECTED
        assert is_mention_command_succeeded(context=reject_context) is False
        assert reject_context.reply.await_args.args == (format_user_characters_error_message(error=domain_err),)

    # Remove success
    remove_context = _make_context(in_guild=True, actor_id=222)
    remove_res = RemoveUserCharacterResult(
        character=UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),
    )
    with patch(
        "handlers.user_characters.mention.remove_user_character",
        new=AsyncMock(return_value=remove_res),
    ) as mock_remove:
        await handle_mention_characters(bot=bot, context=remove_context, args="remove Hero")
    assert get_mention_metric_command(context=remove_context) == "characters.remove"
    assert is_mention_command_succeeded(context=remove_context) is True
    assert mock_remove.await_args is not None
    assert mock_remove.await_args.kwargs["raw_name"] == "Hero"
    assert remove_context.reply.await_args.args == (format_character_removed_message(result=remove_res),)

    # List server characters when no target user is mentioned
    list_server_context = _make_context(in_guild=True, actor_id=222)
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
    list_server_context.guild.name = "Windia Guild"
    with (
        patch(
            "handlers.user_characters.mention.load_server_characters",
            new=AsyncMock(return_value=server_snap),
        ) as mock_server_load,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=list_server_context, args="list")
    mock_server_load.assert_awaited_once()
    assert mock_server_load.await_args is not None
    assert isinstance(mock_server_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_server_load.await_args.kwargs["ctx"].guild_id == 111
    assert get_mention_metric_command(context=list_server_context) == "characters.list"
    assert is_mention_command_succeeded(context=list_server_context) is True
    assert "embed" not in list_server_context.reply.await_args.kwargs
    sent_roster_view = list_server_context.reply.await_args.kwargs["view"]
    assert isinstance(sent_roster_view, ServerCharactersListView)
    assert isinstance(sent_roster_view, CharacterRosterView)
    rows = [child for child in sent_roster_view.container.children if isinstance(child, discord.ui.ActionRow)]
    assert len(rows) == 4
    assert list(rows[0].children) == [sent_roster_view.role_select]
    assert list(rows[1].children) == [sent_roster_view.job_select]
    assert list(rows[2].children) == [sent_roster_view.character_select]
    assert list(rows[3].children) == [sent_roster_view.prev_button, sent_roster_view.next_button]
    assert sent_roster_view.header_text == "## Windia Guild"
    assert sent_roster_view.message is list_server_context.reply.return_value
    assert sent_roster_view.total_pages == 2
    sent_roster_view.stop()

    # Server list delivery failure stops the view and sets ERROR
    failed_server_context = _make_context(in_guild=True, actor_id=222)
    failed_server_context.reply = AsyncMock(return_value=None)
    with (
        patch("handlers.user_characters.mention.load_server_characters", new=AsyncMock(return_value=server_snap)),
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=failed_server_context, args="list")
    assert get_command_metric_outcome(target=failed_server_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=failed_server_context) is False
    failed_roster_view = failed_server_context.reply.await_args.kwargs["view"]
    assert isinstance(failed_roster_view, CharacterRosterView)
    assert failed_roster_view.is_finished() is True

    # List self via explicit mention
    list_self_context = _make_context(in_guild=True, actor_id=222)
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
    parsed_self = ParsedUserCharactersMentionCommand(action="list", target_member=list_self_context.author)
    with (
        patch(
            "handlers.user_characters.mention.resolve_user_characters_mention_command",
            new=AsyncMock(return_value=parsed_self),
        ),
        patch(
            "handlers.user_characters.mention.load_user_characters",
            new=AsyncMock(return_value=self_snap),
        ) as mock_load,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=list_self_context, args="list <@222000000000000001>")
    mock_load.assert_awaited_once()
    assert mock_load.await_args is not None
    assert mock_load.await_args.kwargs["user"] is list_self_context.author
    assert mock_load.await_args.kwargs["use_cache"] is True
    assert mock_load.await_args.kwargs["include_classicrank"] is True
    assert isinstance(mock_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_load.await_args.kwargs["ctx"].guild_id == 111
    assert get_mention_metric_command(context=list_self_context) == "characters.list"
    assert is_mention_command_succeeded(context=list_self_context) is True
    sent_embed = list_self_context.reply.await_args.kwargs["embed"]
    assert isinstance(sent_embed, discord.Embed)
    assert sent_embed.author.name == "Alice's Characters"
    assert sent_embed.description == (
        "**1.** [grouchi](https://classicrank.com/user/windia/grouchi) (Bandit Lv. 60)\n"
        "**2.** Hero\n\n"
        "-# Character info source: [ClassicRank](https://classicrank.com)"
    )

    # List target member and delivery failure handling
    target_member = MagicMock(spec=discord.Member)
    target_member.id = 333
    target_member.display_name = "Bob"
    target_member.display_avatar = MagicMock()
    target_member.display_avatar.url = "https://cdn.discordapp.com/avatars/333/xyz.png"
    list_other_context = _make_context(in_guild=True, actor_id=222)
    list_other_context.reply = AsyncMock(return_value=None)
    other_snap = UserCharactersSnapshot(user_id=333, characters=())
    parsed_other = ParsedUserCharactersMentionCommand(action="list", target_member=target_member)
    with (
        patch(
            "handlers.user_characters.mention.resolve_user_characters_mention_command",
            new=AsyncMock(return_value=parsed_other),
        ),
        patch(
            "handlers.user_characters.mention.load_user_characters",
            new=AsyncMock(return_value=other_snap),
        ) as mock_other_load,
        patch(
            "handlers.user_characters.mention.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)
        ),
    ):
        await handle_mention_characters(bot=bot, context=list_other_context, args="list <@333000000000000001>")
    mock_other_load.assert_awaited_once()
    assert mock_other_load.await_args is not None
    assert mock_other_load.await_args.kwargs["user"] is target_member
    assert mock_other_load.await_args.kwargs["use_cache"] is True
    assert mock_other_load.await_args.kwargs["include_classicrank"] is True
    assert isinstance(mock_other_load.await_args.kwargs["ctx"], GuildContext)
    assert mock_other_load.await_args.kwargs["ctx"].guild_id == 111
    assert get_command_metric_outcome(target=list_other_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=list_other_context) is False


async def test_handle_mention_characters_view():
    bot = MagicMock()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # Missing character name sets characters.view + REJECTED
    missing_name_context = _make_context(in_guild=True)
    await handle_mention_characters(bot=bot, context=missing_name_context, args="view")
    assert get_mention_metric_command(context=missing_name_context) == "characters.view"
    assert get_command_metric_outcome(target=missing_name_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=missing_name_context) is False
    assert missing_name_context.reply.await_args.args == (
        format_user_characters_error_message(error=UserCharactersError.name_missing(action="view")),
    )

    # Successful lookup sends embed and marks succeeded
    view_context = _make_context(in_guild=True)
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
        source=ClassicRankLookupSource.API,
    )
    with (
        patch(
            "handlers.user_characters.mention.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_res),
        ) as mock_lookup,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
        ) as mock_color,
    ):
        await handle_mention_characters(bot=bot, context=view_context, args="view  Asianeu ")

    mock_lookup.assert_awaited_once_with(name="Asianeu")
    mock_color.assert_awaited_once_with(guild_id=111)
    assert get_mention_metric_command(context=view_context) == "characters.view"
    assert is_mention_command_succeeded(context=view_context) is True
    assert "embed" not in view_context.reply.await_args.kwargs
    sent_view = view_context.reply.await_args.kwargs["view"]
    assert isinstance(sent_view, CharacterView)
    assert sent_view.result is lookup_res
    assert sent_view.embed_color == EmbedColor.GOLD.hex_value
    assert sent_view.thumbnail is not None
    assert sent_view.thumbnail.media.url == "https://classicrank.com/api/avatar/windia/Asianeu"

    # Delivery failure sets ERROR and leaves succeeded False
    failed_delivery_context = _make_context(in_guild=True)
    failed_delivery_context.reply = AsyncMock(return_value=None)
    with (
        patch(
            "handlers.user_characters.mention.lookup_classicrank_character",
            new=AsyncMock(return_value=lookup_res),
        ),
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=failed_delivery_context, args="view Asianeu")
    assert get_command_metric_outcome(target=failed_delivery_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=failed_delivery_context) is False

    # Invalid name (e.g. spaces) flows through real lookup_classicrank_character -> REJECTED
    spaces_context = _make_context(in_guild=True)
    await handle_mention_characters(bot=bot, context=spaces_context, args="view Dark Knight")
    assert get_mention_metric_command(context=spaces_context) == "characters.view"
    assert get_command_metric_outcome(target=spaces_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=spaces_context) is False
    assert spaces_context.reply.await_args.args == (
        format_classicrank_error_message(error=ClassicRankError.invalid_name(name="Dark Knight", reason="whitespace")),
    )

    # NOT_FOUND -> REJECTED; upstream failures -> ERROR
    not_found_err = ClassicRankError.not_found(name="Ghost", world="windia")
    not_found_context = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_classicrank_character",
        new=AsyncMock(side_effect=not_found_err),
    ):
        await handle_mention_characters(bot=bot, context=not_found_context, args="view Ghost")
    assert get_command_metric_outcome(target=not_found_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=not_found_context) is False
    assert not_found_context.reply.await_args.args == (format_classicrank_error_message(error=not_found_err),)

    for upstream_err in (
        ClassicRankError.upstream_unavailable(status_code=503),
        ClassicRankError.rate_limited(retry_after_seconds=30.0),
        ClassicRankError.auth_failed(status_code=401),
    ):
        err_context = _make_context(in_guild=True)
        with patch(
            "handlers.user_characters.mention.lookup_classicrank_character",
            new=AsyncMock(side_effect=upstream_err),
        ):
            await handle_mention_characters(bot=bot, context=err_context, args="view Asianeu")
        assert get_command_metric_outcome(target=err_context) is MetricOutcome.ERROR
        assert is_mention_command_succeeded(context=err_context) is False
        assert err_context.reply.await_args.args == (format_classicrank_error_message(error=upstream_err),)


def _make_target(*, user_id: int = 555000000000000001) -> MagicMock:
    target = MagicMock(spec=discord.Member)
    target.id = user_id
    target.bot = False
    target.system = False
    return target


async def test_handle_mention_characters_admin_add_remove_and_authorization():
    bot = MagicMock()
    target = _make_target()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
    prepared = MissingCharacterRegistration(character_name="Unscanned")
    resolve_patch = "services.user_characters.parser.resolve_guild_member_by_id"
    auth_patch = "handlers.user_characters.mention.is_authorized_admin"

    # admin add: prepares for the target with actor and sends a confirm view for the target
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=target)),
        patch(auth_patch, new=AsyncMock(return_value=True)) as auth_mock,
        patch(
            "handlers.user_characters.mention.prepare_add_user_character",
            new=AsyncMock(return_value=prepared),
        ) as prepare_mock,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> add Unscanned")
    auth_mock.assert_awaited_once_with(context=context)
    assert get_mention_metric_command(context=context) == "characters.admin_add"
    assert is_mention_command_succeeded(context=context) is True
    assert prepare_mock.await_args is not None
    assert prepare_mock.await_args.kwargs["user"] is target
    assert prepare_mock.await_args.kwargs["actor"] is context.author
    sent_view = context.reply.await_args.kwargs["view"]
    assert isinstance(sent_view, CharacterRegisterConfirmView)
    assert sent_view.target_user is target
    assert sent_view.author_id == 222
    sent_view.stop()

    # admin remove: removes from target with actor and replies with target-aware message
    removed = RemoveUserCharacterResult(
        character=UserCharacter(id=1, user_id=555000000000000001, name="Hero", normalized_name="hero", created_at=t0),
    )
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=target)),
        patch(auth_patch, new=AsyncMock(return_value=True)),
        patch(
            "handlers.user_characters.mention.remove_user_character",
            new=AsyncMock(return_value=removed),
        ) as remove_mock,
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> remove Hero")
    assert get_mention_metric_command(context=context) == "characters.admin_remove"
    assert remove_mock.await_args is not None
    assert remove_mock.await_args.kwargs["user"] is target
    assert remove_mock.await_args.kwargs["actor"] is context.author
    assert is_mention_command_succeeded(context=context) is True
    assert context.reply.await_args.args == (
        format_character_removed_message(result=removed, target_user_id=555000000000000001),
    )

    # domain rejection formats with the target
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=target)),
        patch(auth_patch, new=AsyncMock(return_value=True)),
        patch(
            "handlers.user_characters.mention.remove_user_character",
            new=AsyncMock(side_effect=UserCharactersError.character_not_found(name="Ghost")),
        ),
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> remove Ghost")
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert "<@555000000000000001>" in context.reply.await_args.args[0]

    # non-admin: authorization fails BEFORE member resolution (zero REST fetch_member calls) or dispatch
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=target)) as resolve_mock,
        patch(auth_patch, new=AsyncMock(return_value=False)),
        patch("handlers.user_characters.mention.remove_user_character", new=AsyncMock()) as remove_mock,
        patch("handlers.user_characters.mention.prepare_add_user_character", new=AsyncMock()) as prepare_mock,
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> remove Hero")
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> add")
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> add Hero")
    resolve_mock.assert_not_awaited()
    remove_mock.assert_not_awaited()
    prepare_mock.assert_not_awaited()
    context.reply.assert_not_awaited()

    # admin parse errors are shown once authorized
    context = _make_context(in_guild=True, actor_id=222)
    with patch(auth_patch, new=AsyncMock(return_value=True)):
        await handle_mention_characters(bot=bot, context=context, args="<@555000000000000001> add")
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert "@user add <character_name>" in context.reply.await_args.args[0]

    # bot target is rejected after authorization
    bot_target = _make_target(user_id=556000000000000001)
    bot_target.bot = True
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=bot_target)),
        patch(auth_patch, new=AsyncMock(return_value=True)),
        patch("handlers.user_characters.mention.prepare_add_user_character", new=AsyncMock()) as prepare_mock,
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@556000000000000001> add Hero")
    prepare_mock.assert_not_awaited()
    assert context.reply.await_args.args == ("Bots cannot have registered characters.",)

    # member not found
    context = _make_context(in_guild=True, actor_id=222)
    with (
        patch(resolve_patch, new=AsyncMock(return_value=None)),
        patch(auth_patch, new=AsyncMock(return_value=True)),
    ):
        await handle_mention_characters(bot=bot, context=context, args="<@557000000000000001> add Hero")
    assert context.reply.await_args.args == ("Could not find server member <@557000000000000001>.",)

    # self-mention (valid and missing-name) behaves like the plain command with no admin check and no member lookup
    context = _make_context(in_guild=True, actor_id=222000000000000001)
    with (
        patch(resolve_patch, new=AsyncMock()) as resolve_mock,
        patch(auth_patch, new=AsyncMock()) as auth_mock,
        patch(
            "handlers.user_characters.mention.prepare_add_user_character",
            new=AsyncMock(return_value=prepared),
        ) as prepare_mock,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.GOLD.hex_value),
        ),
    ):
        context.author.bot = False
        context.author.system = False
        await handle_mention_characters(bot=bot, context=context, args="<@222000000000000001> add Unscanned")
    auth_mock.assert_not_awaited()
    resolve_mock.assert_not_awaited()
    assert get_mention_metric_command(context=context) == "characters.add"
    assert prepare_mock.await_args is not None
    assert prepare_mock.await_args.kwargs["user"] is context.author
    context.reply.await_args.kwargs["view"].stop()

    self_missing_context = _make_context(in_guild=True, actor_id=222000000000000001)
    with patch(auth_patch, new=AsyncMock()) as auth_mock:
        await handle_mention_characters(bot=bot, context=self_missing_context, args="<@222000000000000001> add")
    auth_mock.assert_not_awaited()
    assert get_mention_metric_command(context=self_missing_context) == "characters.add"
    assert "Usage: `characters add <character_name>`" in self_missing_context.reply.await_args.args[0]

    # malformed mention prefix returns unknown action without calling is_authorized_admin
    malformed_context = _make_context(in_guild=True, actor_id=222)
    with patch(auth_patch, new=AsyncMock()) as auth_mock:
        await handle_mention_characters(bot=bot, context=malformed_context, args="<@foo add Hero")
    auth_mock.assert_not_awaited()
    assert get_command_metric_outcome(target=malformed_context) is MetricOutcome.REJECTED
    assert "Unknown characters subcommand" in malformed_context.reply.await_args.args[0]


async def test_handle_mention_who_and_characters_who_cases() -> None:
    bot = MagicMock()
    t0 = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)

    # Top-level who rejects DMs.
    dm_context = _make_context(in_guild=False)
    await handle_mention_who(bot=bot, context=dm_context, args="Hero")
    assert dm_context.reply.await_args.args == (GUILD_ONLY_ERROR,)
    assert get_command_metric_outcome(target=dm_context) is MetricOutcome.REJECTED

    # Top-level who succeeds including "help", multi-word names, optional leading "is", and names starting with "is".
    for raw_args, expected_lookup_name, stored_name in (
        ("help", "help", "Help"),
        ("Multi Word", "Multi Word", "Multi Word"),
        ("is Hero", "Hero", "Hero"),
        ("IS  Multi  Word", "Multi Word", "Multi Word"),
        ("isabel", "isabel", "Isabel"),
    ):
        ctx = _make_context(in_guild=True)
        found = CharacterOwnerLookupResult(
            character=UserCharacter(
                id=1,
                user_id=333,
                name=stored_name,
                normalized_name=stored_name.casefold(),
                created_at=t0,
            ),
            user_id=333,
            display_name="Alice",
        )
        with patch(
            "handlers.user_characters.mention.lookup_server_character_owner",
            new=AsyncMock(return_value=found),
        ) as mock_lookup:
            await handle_mention_who(bot=bot, context=ctx, args=raw_args)
        assert mock_lookup.await_args is not None
        assert mock_lookup.await_args.kwargs["raw_name"] == expected_lookup_name
        assert ctx.reply.await_args.args == (f"{stored_name} is [Alice](<https://discord.com/users/333>)",)
        assert ctx.reply.await_args.kwargs["mention_author"] is False
        assert is_mention_command_succeeded(context=ctx) is True

    # Failed delivery marks MetricOutcome.ERROR.
    failed_send_ctx = _make_context(in_guild=True)
    failed_send_ctx.reply = AsyncMock(return_value=None)
    found = CharacterOwnerLookupResult(
        character=UserCharacter(id=1, user_id=333, name="Hero", normalized_name="hero", created_at=t0),
        user_id=333,
        display_name="Alice",
    )
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ):
        await handle_mention_who(bot=bot, context=failed_send_ctx, args="Hero")
    assert get_command_metric_outcome(target=failed_send_ctx) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=failed_send_ctx) is False

    # Missing name (including bare "is"), overlong name, and unregistered character set MetricOutcome.REJECTED.
    for missing_args in (None, "is"):
        missing_ctx = _make_context(in_guild=True)
        await handle_mention_who(bot=bot, context=missing_ctx, args=missing_args)
        assert get_command_metric_outcome(target=missing_ctx) is MetricOutcome.REJECTED
        assert missing_ctx.reply.await_args.args == (
            format_user_characters_error_message(error=UserCharactersError.name_missing(action="who")),
        )

    long_ctx = _make_context(in_guild=True)
    await handle_mention_who(bot=bot, context=long_ctx, args="a" * 26)
    assert get_command_metric_outcome(target=long_ctx) is MetricOutcome.REJECTED
    assert long_ctx.reply.await_args.args == (
        format_user_characters_error_message(error=UserCharactersError.name_too_long(name="a" * 26, action="who")),
    )

    unreg_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(side_effect=UserCharactersError.character_not_registered()),
    ):
        await handle_mention_who(bot=bot, context=unreg_ctx, args="Ghost")
    assert get_command_metric_outcome(target=unreg_ctx) is MetricOutcome.REJECTED
    assert unreg_ctx.reply.await_args.args == ("That character is not registered.",)

    # Subcommand @grouchibot characters who [is] <name> sets characters.who metric command and replies properly.
    sub_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ):
        await handle_mention_characters(bot=bot, context=sub_ctx, args="who hero")
    assert get_mention_metric_command(context=sub_ctx) == "characters.who"
    assert sub_ctx.reply.await_args.args == ("Hero is [Alice](<https://discord.com/users/333>)",)
    assert is_mention_command_succeeded(context=sub_ctx) is True

    sub_is_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(return_value=found),
    ) as mock_sub_is_lookup:
        await handle_mention_characters(bot=bot, context=sub_is_ctx, args="who is Hero")
    assert mock_sub_is_lookup.await_args is not None
    assert mock_sub_is_lookup.await_args.kwargs["raw_name"] == "Hero"
    assert get_mention_metric_command(context=sub_is_ctx) == "characters.who"
    assert sub_is_ctx.reply.await_args.args == ("Hero is [Alice](<https://discord.com/users/333>)",)
    assert is_mention_command_succeeded(context=sub_is_ctx) is True

    for sub_missing_args in ("who", "who is"):
        sub_missing_ctx = _make_context(in_guild=True)
        await handle_mention_characters(bot=bot, context=sub_missing_ctx, args=sub_missing_args)
        assert get_mention_metric_command(context=sub_missing_ctx) == "characters.who"
        assert get_command_metric_outcome(target=sub_missing_ctx) is MetricOutcome.REJECTED
        assert sub_missing_ctx.reply.await_args.args == (
            format_user_characters_error_message(error=UserCharactersError.name_missing(action="who")),
        )

    sub_unreg_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(side_effect=UserCharactersError.character_not_registered()),
    ):
        await handle_mention_characters(bot=bot, context=sub_unreg_ctx, args="who Ghost")
    assert get_mention_metric_command(context=sub_unreg_ctx) == "characters.who"
    assert get_command_metric_outcome(target=sub_unreg_ctx) is MetricOutcome.REJECTED
    assert sub_unreg_ctx.reply.await_args.args == ("That character is not registered.",)

    # Transient Discord HTTP errors record ERROR, do not mark succeeded, and reply non-pinging GENERIC_ERROR.
    http_err = discord.HTTPException(MagicMock(status=503, reason="Service Unavailable"), "Unavailable")
    top_http_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(side_effect=http_err),
    ):
        await handle_mention_who(bot=bot, context=top_http_ctx, args="Hero")
    assert get_command_metric_outcome(target=top_http_ctx) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=top_http_ctx) is False
    assert top_http_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert top_http_ctx.reply.await_args.kwargs["mention_author"] is False
    top_allowed = top_http_ctx.reply.await_args.kwargs["allowed_mentions"]
    assert top_allowed.users is False and top_allowed.roles is False and top_allowed.everyone is False

    sub_http_ctx = _make_context(in_guild=True)
    with patch(
        "handlers.user_characters.mention.lookup_server_character_owner",
        new=AsyncMock(side_effect=http_err),
    ):
        await handle_mention_characters(bot=bot, context=sub_http_ctx, args="who Hero")
    assert get_mention_metric_command(context=sub_http_ctx) == "characters.who"
    assert get_command_metric_outcome(target=sub_http_ctx) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=sub_http_ctx) is False
    assert sub_http_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert sub_http_ctx.reply.await_args.kwargs["mention_author"] is False
    sub_allowed = sub_http_ctx.reply.await_args.kwargs["allowed_mentions"]
    assert sub_allowed.users is False and sub_allowed.roles is False and sub_allowed.everyone is False
