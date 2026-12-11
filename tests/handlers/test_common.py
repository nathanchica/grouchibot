import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from sqlalchemy.exc import OperationalError

from command_docs.config import CONFIG_COMMAND_DOCS
from data.config.constants import EmbedColor
from data.config.models import ServerConfig
from handlers.common import (
    authorize_guild_admin_config,
    extract_namespace_user_id,
    is_authorized_admin,
    is_mention_command_succeeded,
    mark_mention_command_succeeded,
    reply_admin_group_usage,
    reply_mention_usage,
    validate_interaction_guild,
    validate_mention_guild,
)
from services.errors import AdminPermissionError, DatabaseUnavailableError
from tests.factories import make_server_config
from utils.constants import ADMIN_PERMISSION_ERROR, CONFIG_LOAD_ERROR, GUILD_ONLY_ERROR

_UNSET = object()


def _make_context(*, guild: MagicMock | object | None = _UNSET) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    if guild is _UNSET:
        resolved_guild = MagicMock(spec=discord.Guild)
        resolved_guild.id = 111
        resolved_guild.me = MagicMock(spec=discord.Member)
        resolved_guild.me.display_name = "grouchibot"
        context.guild = resolved_guild
    else:
        context.guild = guild
    return context


def _make_bot(*, display_name: str = "grouchibot") -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.user = MagicMock(spec=discord.ClientUser)
    bot.user.display_name = display_name
    return bot


def _assert_non_pinging_reply(context: MagicMock) -> tuple[tuple[object, ...], dict[str, object]]:
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.await_args
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return args, kwargs


async def test_validate_interaction_guild():
    dm_interaction = MagicMock(spec=discord.Interaction)
    dm_interaction.guild = None
    dm_interaction.response = MagicMock()
    dm_interaction.response.send_message = AsyncMock()

    assert await validate_interaction_guild(interaction=dm_interaction) is False
    dm_interaction.response.send_message.assert_awaited_once_with(GUILD_ONLY_ERROR, ephemeral=True)

    guild_interaction = MagicMock(spec=discord.Interaction)
    guild_interaction.guild = MagicMock(spec=discord.Guild)
    guild_interaction.response = MagicMock()
    guild_interaction.response.send_message = AsyncMock()

    assert await validate_interaction_guild(interaction=guild_interaction) is True
    guild_interaction.response.send_message.assert_not_awaited()


async def test_validate_mention_guild():
    dm_context = _make_context(guild=None)
    assert await validate_mention_guild(context=dm_context) is False
    args, _kwargs = _assert_non_pinging_reply(dm_context)
    assert args == (GUILD_ONLY_ERROR,)

    guild_context = _make_context()
    assert await validate_mention_guild(context=guild_context) is True
    guild_context.reply.assert_not_awaited()


async def test_authorize_guild_admin_config_rejects_dm_before_service_call():
    context = _make_context(guild=None)

    with patch("handlers.common.authorize_server_admin", new=AsyncMock()) as mock_authorize:
        result = await authorize_guild_admin_config(context=context)

    assert result is None
    mock_authorize.assert_not_awaited()
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (GUILD_ONLY_ERROR,)


async def test_authorize_guild_admin_config_returns_config_when_authorized():
    context = _make_context()
    expected = make_server_config(server_id=111, embed_color=EmbedColor.GOLD, admin_role_ids=[999])

    with patch("handlers.common.authorize_server_admin", new=AsyncMock(return_value=expected)) as mock_authorize:
        result = await authorize_guild_admin_config(context=context)

    assert result is expected
    mock_authorize.assert_awaited_once_with(guild_id=111, user=context.author)
    context.reply.assert_not_awaited()


async def test_authorize_guild_admin_config_handles_permission_error():
    context = _make_context()

    with patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=AdminPermissionError())):
        result = await authorize_guild_admin_config(context=context)

    assert result is None
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (ADMIN_PERMISSION_ERROR,)


@pytest.mark.parametrize(
    "db_error",
    [
        OperationalError("SELECT 1", {}, Exception("unreachable")),
        DatabaseUnavailableError("down"),
        TimeoutError("timed out"),
    ],
)
async def test_authorize_guild_admin_config_propagates_database_errors(db_error: Exception):
    context = _make_context()

    with (
        patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=db_error)),
        pytest.raises(type(db_error)) as exc_info,
    ):
        await authorize_guild_admin_config(context=context)

    assert exc_info.value is db_error
    context.reply.assert_not_awaited()


async def test_authorize_guild_admin_config_logs_and_replies_on_non_db_error(caplog: pytest.LogCaptureFixture):
    context = _make_context()

    with (
        caplog.at_level(logging.ERROR),
        patch("handlers.common.authorize_server_admin", new=AsyncMock(side_effect=RuntimeError("bad config"))),
    ):
        result = await authorize_guild_admin_config(context=context)

    assert result is None
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (CONFIG_LOAD_ERROR,)
    assert "Failed to load server config for server 111" in caplog.text


@pytest.mark.parametrize(("returned_config", "expected"), [(make_server_config(server_id=111), True), (None, False)])
async def test_is_authorized_admin(returned_config: ServerConfig | None, expected: bool):
    context = _make_context()

    with patch(
        "handlers.common.authorize_guild_admin_config", new=AsyncMock(return_value=returned_config)
    ) as mock_auth:
        result = await is_authorized_admin(context=context)

    assert result is expected
    mock_auth.assert_awaited_once_with(context=context)


async def test_reply_mention_usage_in_guild_and_dm():
    bot = _make_bot(display_name="GlobalBot")
    guild_context = _make_context()
    guild_context.guild.me.display_name = "GuildBot"

    with patch(
        "handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.BLURPLE.hex_value)
    ) as mock_color:
        await reply_mention_usage(bot=bot, context=guild_context, doc=CONFIG_COMMAND_DOCS, command_path="config")

    mock_color.assert_awaited_once_with(guild_id=111)
    args, kwargs = _assert_non_pinging_reply(guild_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.BLURPLE.hex_value
    assert embed.fields[0].name == "@GuildBot config"

    dm_context = _make_context(guild=None)
    with patch(
        "handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)
    ) as mock_dm_color:
        await reply_mention_usage(bot=bot, context=dm_context, doc=CONFIG_COMMAND_DOCS, command_path="config")

    mock_dm_color.assert_awaited_once_with(guild_id=None)
    dm_args, dm_kwargs = _assert_non_pinging_reply(dm_context)
    assert dm_args == ()
    dm_embed = dm_kwargs["embed"]
    assert isinstance(dm_embed, discord.Embed)
    assert dm_embed.fields[0].name == "@GlobalBot config"


async def test_reply_mention_usage_top_level_omits_command_path():
    bot = _make_bot(display_name="GlobalBot")
    guild_context = _make_context()
    guild_context.guild.me.display_name = "GuildBot"

    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.GREEN.hex_value)) as mock_color:
        await reply_mention_usage(bot=bot, context=guild_context, doc=CONFIG_COMMAND_DOCS)

    mock_color.assert_awaited_once_with(guild_id=111)
    args, kwargs = _assert_non_pinging_reply(guild_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.GREEN.hex_value
    assert embed.fields[0].name == "@GuildBot"
    assert embed.fields[0].value.startswith("```\n@GuildBot\n")
    assert embed.fields[1].name == "@GuildBot show [view]"


async def test_reply_admin_group_usage_authorizes_and_uses_config_color():
    bot = _make_bot()
    unauthorized_context = _make_context()

    with (
        patch("handlers.common.authorize_guild_admin_config", new=AsyncMock(return_value=None)),
        patch("handlers.common.get_embed_color", new=AsyncMock()) as mock_get_color,
    ):
        await reply_admin_group_usage(
            bot=bot,
            context=unauthorized_context,
            doc=CONFIG_COMMAND_DOCS,
            command_path="config",
        )

    unauthorized_context.reply.assert_not_awaited()
    mock_get_color.assert_not_awaited()

    authorized_context = _make_context()
    authorized_context.guild.me.display_name = "CustomBot"
    config = make_server_config(server_id=111, embed_color=EmbedColor.GOLD, admin_role_ids=[999])

    with (
        patch("handlers.common.authorize_guild_admin_config", new=AsyncMock(return_value=config)) as mock_auth,
        patch("handlers.common.get_embed_color", new=AsyncMock()) as mock_get_color,
    ):
        await reply_admin_group_usage(
            bot=bot,
            context=authorized_context,
            doc=CONFIG_COMMAND_DOCS,
            command_path="config",
        )

    mock_auth.assert_awaited_once_with(context=authorized_context)
    mock_get_color.assert_not_awaited()
    args, kwargs = _assert_non_pinging_reply(authorized_context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "config"
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    assert embed.fields[0].name == "@CustomBot config"


async def test_mention_command_succeeded_flag_and_reply_mention_usage_return_value():
    context = _make_context()
    assert is_mention_command_succeeded(context=context) is False

    mark_mention_command_succeeded(context=context)
    assert is_mention_command_succeeded(context=context) is True

    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    ctx_for_reply = _make_context()
    ctx_for_reply.reply = AsyncMock(return_value=sent_message)
    with patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)):
        returned = await reply_mention_usage(
            bot=bot,
            context=ctx_for_reply,
            doc=CONFIG_COMMAND_DOCS,
            command_path="config",
        )
    assert returned is sent_message

    with (
        patch("handlers.common.get_embed_color", new=AsyncMock(return_value=EmbedColor.AQUA.hex_value)),
        patch("handlers.common.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        failed = await reply_mention_usage(
            bot=bot,
            context=ctx_for_reply,
            doc=CONFIG_COMMAND_DOCS,
            command_path="config",
        )
    assert failed is None


def test_extract_namespace_user_id():
    member = SimpleNamespace(id=555)
    for raw_value, expected in (
        (member, 555),
        (555, 555),
        (" 555 ", 555),
        (True, None),
        ("abc", None),
        ("   ", None),
        (None, None),
    ):
        ix = SimpleNamespace(namespace=SimpleNamespace(user=raw_value))
        assert extract_namespace_user_id(interaction=ix) == expected  # type: ignore[arg-type]

    assert extract_namespace_user_id(interaction=SimpleNamespace()) is None  # type: ignore[arg-type]
    custom_ix = SimpleNamespace(namespace=SimpleNamespace(target=777))
    assert extract_namespace_user_id(interaction=custom_ix, param_name="target") == 777  # type: ignore[arg-type]
