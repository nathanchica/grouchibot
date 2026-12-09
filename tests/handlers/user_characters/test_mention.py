from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from command_docs.user_characters import CHARACTERS_COMMAND_DOCS
from data.config.constants import EmbedColor
from data.metrics.constants import MetricOutcome
from data.user_characters.models import UserCharacter
from handlers.common import (
    get_command_metric_outcome,
    get_mention_metric_command,
    is_mention_command_succeeded,
)
from handlers.user_characters.mention import handle_mention_characters
from services.context import GuildContext
from services.user_characters.errors import UserCharactersError, UserCharactersErrorCode
from services.user_characters.parser import (
    ParsedUserCharactersMentionCommand,
    UserCharactersMentionParseResult,
)
from services.user_characters.types import (
    AddUserCharacterResult,
    RemoveUserCharacterResult,
    UserCharactersSnapshot,
)
from utils.constants import GUILD_ONLY_ERROR
from views.user_characters.formatting import (
    format_character_added_message,
    format_character_removed_message,
    format_user_characters_error_message,
)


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

    # Add success marks succeeded even before/regardless of reply return and formats confirmation
    add_context = _make_context(in_guild=True, actor_id=222)
    add_res = AddUserCharacterResult(
        character=UserCharacter(id=1, user_id=222, name="Dark Knight", normalized_name="dark knight", created_at=t0),
    )
    with patch("handlers.user_characters.mention.add_user_character", new=AsyncMock(return_value=add_res)) as mock_add:
        await handle_mention_characters(bot=bot, context=add_context, args="add  Dark   Knight ")

    assert get_mention_metric_command(context=add_context) == "characters.add"
    assert is_mention_command_succeeded(context=add_context) is True
    assert mock_add.await_args.kwargs["user"] is add_context.author
    assert mock_add.await_args.kwargs["raw_name"] == "Dark Knight"
    assert isinstance(mock_add.await_args.kwargs["ctx"], GuildContext)
    assert add_context.reply.await_args.args == (format_character_added_message(result=add_res),)

    # Add domain rejection sets REJECTED and leaves succeeded False
    cap_err = UserCharactersError.capacity_reached(max_characters=10, current_count=10)
    cap_context = _make_context(in_guild=True, actor_id=222)
    with patch("handlers.user_characters.mention.add_user_character", new=AsyncMock(side_effect=cap_err)):
        await handle_mention_characters(bot=bot, context=cap_context, args="add Eleventh")
    assert get_command_metric_outcome(target=cap_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=cap_context) is False
    assert cap_context.reply.await_args.args == (format_user_characters_error_message(error=cap_err),)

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
    assert mock_remove.await_args.kwargs["raw_name"] == "Hero"
    assert remove_context.reply.await_args.args == (format_character_removed_message(result=remove_res),)

    # List self
    list_self_context = _make_context(in_guild=True, actor_id=222)
    self_snap = UserCharactersSnapshot(
        user_id=222,
        characters=(UserCharacter(id=1, user_id=222, name="Hero", normalized_name="hero", created_at=t0),),
    )
    with (
        patch(
            "handlers.user_characters.mention.load_user_characters",
            new=AsyncMock(return_value=self_snap),
        ) as mock_load,
        patch(
            "handlers.user_characters.mention.get_embed_color",
            new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value),
        ),
    ):
        await handle_mention_characters(bot=bot, context=list_self_context, args="list")
    mock_load.assert_awaited_once_with(user=list_self_context.author, use_cache=False)
    assert get_mention_metric_command(context=list_self_context) == "characters.list"
    assert is_mention_command_succeeded(context=list_self_context) is True
    sent_embed = list_self_context.reply.await_args.kwargs["embed"]
    assert isinstance(sent_embed, discord.Embed)
    assert sent_embed.author.name == "Alice's Characters"
    assert sent_embed.description == "**1.** Hero"

    # List target member and delivery failure handling
    target_member = MagicMock(spec=discord.Member)
    target_member.id = 333
    target_member.display_name = "Bob"
    target_member.display_avatar = MagicMock()
    target_member.display_avatar.url = "https://cdn.discordapp.com/avatars/333/xyz.png"
    list_other_context = _make_context(in_guild=True, actor_id=222)
    list_other_context.reply = AsyncMock(return_value=None)
    other_snap = UserCharactersSnapshot(user_id=333, characters=())
    parsed_other = UserCharactersMentionParseResult(
        command=ParsedUserCharactersMentionCommand(action="list", target_member=target_member),
        action="list",
    )
    with (
        patch(
            "handlers.user_characters.mention.parse_user_characters_mention_args",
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
        await handle_mention_characters(bot=bot, context=list_other_context, args="list <@333>")
    mock_other_load.assert_awaited_once_with(user=target_member, use_cache=False)
    assert get_command_metric_outcome(target=list_other_context) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=list_other_context) is False
