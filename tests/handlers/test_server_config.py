from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from command_docs.server_config import SERVER_CONFIG_COMMAND_DOCS
from data.server_config.constants import EmbedColor
from handlers.common import is_mention_command_succeeded
from handlers.server_config import (
    handle_edit_server_config,
    handle_reset_server_config,
    handle_server_config_usage,
    handle_show_server_config,
)
from tests.factories import make_server_config
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import SELF_LOCKOUT_ERROR
from views.server_config.reset import ServerConfigResetConfirmView


def _make_role(role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    role.is_default = MagicMock(return_value=False)
    return role


def _make_emoji(emoji_id: int, name: str) -> MagicMock:
    emoji = MagicMock(spec=discord.Emoji)
    emoji.id = emoji_id
    emoji.name = name
    emoji.__str__ = MagicMock(return_value=f"<:{name}:{emoji_id}>")
    return emoji


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    mods = _make_role(999, "Mods")
    guild.roles = [mods]
    guild.get_role = MagicMock(side_effect=lambda rid: mods if rid == 999 else None)
    star = _make_emoji(555001, "customstar")
    guild.emojis = [star]
    guild.get_emoji = MagicMock(side_effect=lambda eid: star if eid == 555001 else None)
    return guild


def _make_context(
    *,
    author_roles: list[int] | None = None,
    permissions: discord.Permissions | None = None,
    reply_message: MagicMock | None = None,
) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.guild = _make_guild()
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.author.roles = [
        _make_role(rid, f"Role{rid}") for rid in (author_roles if author_roles is not None else [999])
    ]
    context.author.guild_permissions = permissions if permissions is not None else discord.Permissions.none()
    context.reply = AsyncMock(return_value=reply_message or MagicMock(spec=discord.Message))
    return context


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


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


async def test_handle_server_config_usage_delegates_to_reply_admin_group_usage():
    bot = _make_bot()
    context = _make_context()

    with patch("handlers.server_config.reply_admin_group_usage", new=AsyncMock()) as mock_usage:
        await handle_server_config_usage(bot=bot, context=context)

    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=SERVER_CONFIG_COMMAND_DOCS,
        command_path="config",
    )
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_show_server_config_returns_early_when_unauthorized():
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_show_server_config(context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_show_server_config_replies_with_formatted_config_embed():
    context = _make_context()
    config = make_server_config(
        server_id=111,
        embed_color=EmbedColor.GOLD,
        admin_role_ids=[999, 404404],
        blocked_role_ids=[888],
        fame_emoji_id="555001",
        defame_emoji_id="999999",
    )

    with patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)):
        await handle_show_server_config(context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "view" not in kwargs
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Server Configuration"
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    fields = {field.name: field.value for field in embed.fields}
    assert list(fields) == [
        "Embed Color",
        "Admin Roles",
        "Blocked Roles",
        "Party Divider Role",
        "Fame Emoji (+1)",
        "Defame Emoji (-1)",
    ]
    assert "`gold` (`#F1C40F`)" in fields["Embed Color"]
    assert "<@&999>" in fields["Admin Roles"]
    assert "Deleted role (`404404`)" in fields["Admin Roles"]
    assert "Deleted role (`888`)" in fields["Blocked Roles"]
    assert "Not set" in fields["Party Divider Role"]
    assert "<:customstar:555001>" in fields["Fame Emoji (+1)"]
    assert "unavailable in this server" in fields["Defame Emoji (-1)"]
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_edit_server_config_returns_early_when_unauthorized():
    bot = _make_bot()
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_edit_server_config(bot=bot, context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()


async def test_handle_edit_server_config_replies_with_edit_view_and_binds_message():
    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    config = make_server_config(
        server_id=111,
        embed_color=EmbedColor.TEAL,
        admin_role_ids=[999],
        fame_emoji_id="555001",
        defame_emoji_id="👎",
    )

    with patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)):
        await handle_edit_server_config(bot=bot, context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "embed" not in kwargs
    view = kwargs["view"]
    assert isinstance(view, ServerConfigEditView)
    assert view.author_id == context.author.id
    assert view.config == config
    assert view.guild is context.guild
    assert view.bot is bot
    assert view.message is sent_message
    assert view.container.accent_color == EmbedColor.TEAL.hex_value
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_reset_server_config_returns_early_when_unauthorized():
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_reset_server_config(context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()


async def test_handle_reset_server_config_blocks_self_lockout_before_sending_view():
    context = _make_context(author_roles=[999], permissions=discord.Permissions.none())
    config = make_server_config(server_id=111, admin_role_ids=[999])

    with patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)):
        await handle_reset_server_config(context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == (SELF_LOCKOUT_ERROR,)
    assert "view" not in kwargs
    assert "embed" not in kwargs
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_reset_server_config_sends_confirmation_prompt_and_binds_message():
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(
        author_roles=[999],
        permissions=discord.Permissions(moderate_members=True),
        reply_message=sent_message,
    )
    config = make_server_config(
        server_id=111,
        embed_color=EmbedColor.RED,
        admin_role_ids=[999],
        fame_emoji_id="⭐",
    )

    with patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)):
        await handle_reset_server_config(context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Reset Server Configuration?"
    assert embed.color is not None and embed.color.value == EmbedColor.RED.hex_value

    view = kwargs["view"]
    assert isinstance(view, ServerConfigResetConfirmView)
    assert view.author_id == context.author.id
    assert view.config == config
    assert view.guild is context.guild
    assert view.message is sent_message
    assert is_mention_command_succeeded(context=context) is True

    failed_reply_context = _make_context(
        author_roles=[999],
        permissions=discord.Permissions(moderate_members=True),
    )
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)),
        patch("handlers.server_config.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_reset_server_config(context=failed_reply_context)
    assert is_mention_command_succeeded(context=failed_reply_context) is False
