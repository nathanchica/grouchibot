from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from command_docs.server_config import (
    DAILY_LEVELUP_CONFIG_COMMAND_DOCS,
    GUILD_ROSTER_WATCH_CONFIG_COMMAND_DOCS,
    SERVER_CONFIG_COMMAND_DOCS,
)
from data.metrics.constants import MetricOutcome
from domain.server_config.constants import EmbedColor
from handlers.common import get_command_metric_outcome, is_mention_command_succeeded
from handlers.server_config import (
    handle_daily_levelup_config_usage,
    handle_edit_daily_levelup_config,
    handle_edit_guild_roster_watch_config,
    handle_edit_server_config,
    handle_guild_roster_watch_config_usage,
    handle_reset_daily_levelup_config,
    handle_reset_guild_roster_watch_config,
    handle_reset_server_config,
    handle_server_config_usage,
    handle_show_daily_levelup_config,
    handle_show_guild_roster_watch_config,
    handle_show_server_config,
)
from tests.factories import make_daily_levelup_config, make_guild_roster_watch_config, make_server_config
from tests.handlers.helpers import assert_non_pinging_reply
from views.server_config.daily_levelup_editor import DailyLevelupConfigEditView
from views.server_config.editor import ServerConfigEditView
from views.server_config.formatting import SELF_LOCKOUT_ERROR
from views.server_config.guild_roster_watch_editor import GuildRosterWatchConfigEditView
from views.server_config.reset import (
    DailyLevelupResetConfirmView,
    GuildRosterWatchResetConfirmView,
    ServerConfigResetConfirmView,
)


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


def _embed_fields_map(embed: discord.Embed) -> dict[str, str]:
    fields: dict[str, str] = {}
    for field in embed.fields:
        assert field.name is not None and field.value is not None
        fields[field.name] = field.value
    return fields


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
    daily_config = make_daily_levelup_config(
        server_id=111,
        channel_id=777,
        allowed_role_ids=[999],
    )

    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)),
        patch(
            "handlers.server_config.get_server_daily_levelup_config",
            new=AsyncMock(return_value=daily_config),
        ),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=False),
        patch(
            "handlers.server_config.get_server_guild_roster_watch_config",
            new=AsyncMock(),
        ) as mock_get_watch,
    ):
        await handle_show_server_config(context=context)

    mock_get_watch.assert_not_awaited()
    args, kwargs = assert_non_pinging_reply(context)
    assert args == ()
    assert "view" not in kwargs
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Server Configuration"
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    fields = _embed_fields_map(embed)
    assert list(fields) == [
        "Embed Color",
        "Admin Roles",
        "Blocked Roles",
        "Party Divider Role",
        "Fame Emoji (+1)",
        "Defame Emoji (-1)",
        "Daily Level-Up",
        "Guild Roster Watch",
    ]
    assert "`gold` (`#F1C40F`)" in fields["Embed Color"]
    assert "<@&999>" in fields["Admin Roles"]
    assert "Deleted role (`404404`)" in fields["Admin Roles"]
    assert "Deleted role (`888`)" in fields["Blocked Roles"]
    assert "Not set" in fields["Party Divider Role"]
    assert "<:customstar:555001>" in fields["Fame Emoji (+1)"]
    assert "unavailable in this server" in fields["Defame Emoji (-1)"]
    assert "Active (<#777>, 1 role)" in fields["Daily Level-Up"]
    assert "config dailylevelup show" in fields["Daily Level-Up"]
    assert fields["Guild Roster Watch"] == "Currently disabled."
    assert is_mention_command_succeeded(context=context) is True

    # When ClassicRank API access is enabled, load the watch config and format its compact status.
    enabled_context = _make_context()
    watch_config = make_guild_roster_watch_config(server_id=111, channel_id=888, guild_names=("ChaneI",))
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=config)),
        patch(
            "handlers.server_config.get_server_daily_levelup_config",
            new=AsyncMock(return_value=daily_config),
        ),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=True),
        patch(
            "handlers.server_config.get_server_guild_roster_watch_config",
            new=AsyncMock(return_value=watch_config),
        ) as mock_get_watch_enabled,
    ):
        await handle_show_server_config(context=enabled_context)

    mock_get_watch_enabled.assert_awaited_once()
    _, enabled_kwargs = assert_non_pinging_reply(enabled_context)
    enabled_embed = enabled_kwargs["embed"]
    assert isinstance(enabled_embed, discord.Embed)
    enabled_fields = _embed_fields_map(enabled_embed)
    assert "Active (<#888>, 1 guild)" in enabled_fields["Guild Roster Watch"]
    assert "config guildrosterwatch show" in enabled_fields["Guild Roster Watch"]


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

    args, kwargs = assert_non_pinging_reply(context)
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

    args, kwargs = assert_non_pinging_reply(context)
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

    args, kwargs = assert_non_pinging_reply(context)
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


async def test_handle_daily_levelup_config_usage_delegates_to_reply_admin_group_usage():
    bot = _make_bot()
    context = _make_context()

    with patch("handlers.server_config.reply_admin_group_usage", new=AsyncMock()) as mock_usage:
        await handle_daily_levelup_config_usage(bot=bot, context=context)

    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=DAILY_LEVELUP_CONFIG_COMMAND_DOCS,
        command_path="config dailylevelup",
    )


async def test_handle_show_daily_levelup_config_returns_early_when_unauthorized():
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_show_daily_levelup_config(context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_show_daily_levelup_config_formats_embed_and_permission_warnings():
    context = _make_context()
    server_config = make_server_config(server_id=111, embed_color=EmbedColor.TEAL, admin_role_ids=[999])
    daily_config = make_daily_levelup_config(
        server_id=111,
        channel_id=777,
        allowed_role_ids=[999],
        message="Custom greeting!",
    )

    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch(
            "handlers.server_config.get_server_daily_levelup_config",
            new=AsyncMock(return_value=daily_config),
        ),
        patch(
            "handlers.server_config.resolve_daily_levelup_missing_channel_permissions",
            new=AsyncMock(return_value=("attach_files",)),
        ),
    ):
        await handle_show_daily_levelup_config(context=context)

    args, kwargs = assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Daily Level-Up Configuration"
    assert embed.color is not None and embed.color.value == EmbedColor.TEAL.hex_value
    fields = _embed_fields_map(embed)
    assert "Active" in fields["Status"]
    assert fields["Announcement Channel"] == "<#777>"
    assert fields["Allowed Roles"] == "<@&999>"
    assert fields["Message"] == "Custom greeting!"
    assert "Attach Files" in fields["Channel Permissions Warning"]
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_edit_daily_levelup_config_returns_early_when_unauthorized():
    bot = _make_bot()
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_edit_daily_levelup_config(bot=bot, context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_edit_daily_levelup_config_replies_with_editor_and_binds_message():
    bot = _make_bot()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    server_config = make_server_config(server_id=111, embed_color=EmbedColor.BLURPLE, admin_role_ids=[999])
    daily_config = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])

    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch(
            "handlers.server_config.get_server_daily_levelup_config",
            new=AsyncMock(return_value=daily_config),
        ),
        patch(
            "handlers.server_config.resolve_daily_levelup_missing_channel_permissions",
            new=AsyncMock(return_value=("embed_links",)),
        ),
    ):
        await handle_edit_daily_levelup_config(bot=bot, context=context)

    _, kwargs = assert_non_pinging_reply(context)
    view = kwargs["view"]
    assert isinstance(view, DailyLevelupConfigEditView)
    assert view.author_id == context.author.id
    assert view.config == daily_config
    assert view.missing_permissions == ("embed_links",)
    assert view.bot is bot
    assert view.message is sent_message
    assert view.container.accent_color == EmbedColor.BLURPLE.hex_value
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_reset_daily_levelup_config_returns_early_when_unauthorized():
    context = _make_context()

    with patch(
        "handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=None)
    ) as mock_auth:
        await handle_reset_daily_levelup_config(context=context)

    mock_auth.assert_awaited_once_with(context=context)
    context.reply.assert_not_awaited()
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_reset_daily_levelup_config_sends_confirmation_prompt_and_binds_message():
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    server_config = make_server_config(server_id=111, embed_color=EmbedColor.RED, admin_role_ids=[999])
    daily_config = make_daily_levelup_config(server_id=111, channel_id=777, allowed_role_ids=[999])

    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch(
            "handlers.server_config.get_server_daily_levelup_config",
            new=AsyncMock(return_value=daily_config),
        ),
    ):
        await handle_reset_daily_levelup_config(context=context)

    _, kwargs = assert_non_pinging_reply(context)
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Reset Daily Level-Up Settings?"
    assert embed.color is not None and embed.color.value == EmbedColor.RED.hex_value
    view = kwargs["view"]
    assert isinstance(view, DailyLevelupResetConfirmView)
    assert view.message is sent_message
    assert is_mention_command_succeeded(context=context) is True


async def test_guild_roster_watch_handlers_gate_disabled_after_auth():
    bot = _make_bot()
    server_config = make_server_config(server_id=111, embed_color=EmbedColor.AQUA, admin_role_ids=[999])

    # Unauthorized callers stop before the feature gate replies.
    for call in (
        lambda ctx: handle_guild_roster_watch_config_usage(bot=bot, context=ctx),
        lambda ctx: handle_show_guild_roster_watch_config(context=ctx),
        lambda ctx: handle_edit_guild_roster_watch_config(bot=bot, context=ctx),
        lambda ctx: handle_reset_guild_roster_watch_config(context=ctx),
    ):
        unauth_ctx = _make_context()
        with (
            patch(
                "handlers.server_config.authorize_guild_admin_server_config",
                new=AsyncMock(return_value=None),
            ),
            patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=False) as mock_enabled,
        ):
            await call(unauth_ctx)
        mock_enabled.assert_not_called()
        unauth_ctx.reply.assert_not_awaited()
        assert is_mention_command_succeeded(context=unauth_ctx) is False

    # Authorized admins receive the disabled message across all four commands when API key is unset.
    for call in (
        lambda ctx: handle_guild_roster_watch_config_usage(bot=bot, context=ctx),
        lambda ctx: handle_show_guild_roster_watch_config(context=ctx),
        lambda ctx: handle_edit_guild_roster_watch_config(bot=bot, context=ctx),
        lambda ctx: handle_reset_guild_roster_watch_config(context=ctx),
    ):
        disabled_ctx = _make_context()
        with (
            patch(
                "handlers.server_config.authorize_guild_admin_server_config",
                new=AsyncMock(return_value=server_config),
            ),
            patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=False),
        ):
            await call(disabled_ctx)
        args, kwargs = assert_non_pinging_reply(disabled_ctx)
        assert args == ("This feature is currently disabled.",)
        assert "embed" not in kwargs and "view" not in kwargs
        assert get_command_metric_outcome(target=disabled_ctx) is MetricOutcome.REJECTED
        assert is_mention_command_succeeded(context=disabled_ctx) is False


async def test_guild_roster_watch_handlers_when_enabled():
    bot = _make_bot()
    bot.user = MagicMock(display_name="grouchibot")
    server_config = make_server_config(server_id=111, embed_color=EmbedColor.TEAL, admin_role_ids=[999])
    watch_config = make_guild_roster_watch_config(server_id=111, channel_id=777, guild_names=("ChaneI",))

    assert SERVER_CONFIG_COMMAND_DOCS.get_child(name="guildrosterwatch") == GUILD_ROSTER_WATCH_CONFIG_COMMAND_DOCS
    assert GUILD_ROSTER_WATCH_CONFIG_COMMAND_DOCS.aliases == ("guildwatch",)

    # Usage command.
    usage_ctx = _make_context()
    usage_ctx.guild.me = MagicMock(display_name="grouchibot")
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=True),
    ):
        await handle_guild_roster_watch_config_usage(bot=bot, context=usage_ctx)
    _, usage_kwargs = assert_non_pinging_reply(usage_ctx)
    usage_embed = usage_kwargs["embed"]
    assert isinstance(usage_embed, discord.Embed)
    assert usage_embed.title == "config guildrosterwatch [guildwatch]"
    # Bare group usage stays unmarked so edit-to-rerun works within the idempotency window.
    assert is_mention_command_succeeded(context=usage_ctx) is False

    # Show command.
    show_ctx = _make_context()
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=True),
        patch(
            "handlers.server_config.get_server_guild_roster_watch_config",
            new=AsyncMock(return_value=watch_config),
        ),
        patch(
            "handlers.server_config.resolve_guild_roster_watch_missing_channel_permissions",
            new=AsyncMock(return_value=("embed_links",)),
        ),
    ):
        await handle_show_guild_roster_watch_config(context=show_ctx)
    _, show_kwargs = assert_non_pinging_reply(show_ctx)
    show_embed = show_kwargs["embed"]
    assert isinstance(show_embed, discord.Embed)
    assert show_embed.title == "Guild Roster Watch Configuration"
    assert show_embed.color is not None and show_embed.color.value == EmbedColor.TEAL.hex_value
    show_fields = _embed_fields_map(show_embed)
    assert "Active" in show_fields["Status"]
    assert show_fields["Announcement Channel"] == "<#777>"
    assert "1. ChaneI" in show_fields["Registered Guilds (1/10)"]
    assert "Embed Links" in show_fields["Channel Permissions Warning"]
    assert is_mention_command_succeeded(context=show_ctx) is True

    # Edit command.
    edit_msg = MagicMock(spec=discord.Message)
    edit_ctx = _make_context(reply_message=edit_msg)
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=True),
        patch(
            "handlers.server_config.get_server_guild_roster_watch_config",
            new=AsyncMock(return_value=watch_config),
        ),
        patch(
            "handlers.server_config.resolve_guild_roster_watch_missing_channel_permissions",
            new=AsyncMock(return_value=("view_channel",)),
        ),
    ):
        await handle_edit_guild_roster_watch_config(bot=bot, context=edit_ctx)
    _, edit_kwargs = assert_non_pinging_reply(edit_ctx)
    edit_view = edit_kwargs["view"]
    assert isinstance(edit_view, GuildRosterWatchConfigEditView)
    assert edit_view.config == watch_config
    assert edit_view.missing_permissions == ("view_channel",)
    assert edit_view.message is edit_msg
    assert edit_view.container.accent_color == EmbedColor.TEAL.hex_value
    assert is_mention_command_succeeded(context=edit_ctx) is True

    # Reset command.
    reset_msg = MagicMock(spec=discord.Message)
    reset_ctx = _make_context(reply_message=reset_msg)
    with (
        patch("handlers.server_config.authorize_guild_admin_server_config", new=AsyncMock(return_value=server_config)),
        patch("handlers.server_config.is_guild_roster_watch_enabled", return_value=True),
        patch(
            "handlers.server_config.get_server_guild_roster_watch_config",
            new=AsyncMock(return_value=watch_config),
        ),
    ):
        await handle_reset_guild_roster_watch_config(context=reset_ctx)
    _, reset_kwargs = assert_non_pinging_reply(reset_ctx)
    reset_embed = reset_kwargs["embed"]
    assert isinstance(reset_embed, discord.Embed)
    assert reset_embed.title == "Reset Guild Roster Watch Settings?"
    reset_view = reset_kwargs["view"]
    assert isinstance(reset_view, GuildRosterWatchResetConfirmView)
    assert reset_view.message is reset_msg
    assert is_mention_command_succeeded(context=reset_ctx) is True
