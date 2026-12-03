import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from bot import (
    DatabaseUnavailableAppError,
    DatabaseUnavailableCommandError,
    GrouchiBot,
    GrouchiCommandTree,
    UserTimedOutAppError,
    UserTimedOutCommandError,
)
from cogs.config import ConfigCog
from cogs.fame import FameCog
from cogs.profile import ProfileCog
from cogs.time import TimeCog
from cogs.timeout import TimeoutCog
from db.errors import TimeoutLookupError
from db.models import ServerConfig, UserTimeout
from utils.constants import GENERIC_ERROR
from views.common import (
    authorize_admin_config,
    authorize_admin_interaction,
    authorize_caller_interaction,
    format_timeout_notice,
    sanitize_db_error_message,
)
from views.config.editor import ConfigEditView
from views.config.formatting import CONFIG_SAVE_ERROR
from views.config.reset import ConfigResetConfirmView
from views.fame.card import GiveFameButton
from views.timeout.list_view import TimeoutListView


def _make_member(*, user_id: int = 222, roles: list[int] | None = None) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.system = False
    member.display_name = f"user_{user_id}"
    member.roles = [MagicMock(id=rid) for rid in (roles or [999])]
    member.guild_permissions = discord.Permissions.none()
    return member


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    return guild


async def test_mention_commands_block_timed_out_user_and_timed_out_admin_including_self_cancel():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))
    await bot.add_cog(TimeoutCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    guild = _make_guild()
    timed_out_admin = _make_member(user_id=222, roles=[999])
    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = timed_out_admin
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch("services.timeout.actions.cancel_user_timeout", new=AsyncMock()) as mock_cancel,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        # Known mention commands (including timeout cancel @self and message edits) are blocked
        for content in (
            f"<@{fake_bot_user.id}> config show",
            f"<@{fake_bot_user.id}> timeout cancel <@222>",
            f"<@{fake_bot_user.id}> unknowncmd",
        ):
            mock_reply.reset_mock()
            await bot.process_commands(make_msg(content))
            await asyncio.sleep(0)
            mock_reply.assert_awaited_once()
            assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)
            assert mock_reply.await_args.kwargs["mention_author"] is False
            assert mock_reply.await_args.kwargs["delete_after"] == 10.0

        # Edited message also blocked
        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)

    mock_cfg.assert_not_awaited()
    mock_cancel.assert_not_awaited()


async def test_bot_on_command_error_routes_non_timeout_check_failure_to_super():
    bot = GrouchiBot(connect_db=False)
    ctx = MagicMock(spec=commands.Context)
    ctx.reply = AsyncMock()

    timeout_err = UserTimedOutCommandError(expires_at=datetime.now(UTC) + timedelta(minutes=5))
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super:
        await bot.on_command_error(ctx, timeout_err)
        ctx.reply.assert_awaited_once()
        mock_super.assert_not_called()

        other_err = commands.CheckFailure("other")
        await bot.on_command_error(ctx, other_err)
        mock_super.assert_awaited_once_with(ctx, other_err)


async def test_slash_command_tree_blocks_timed_out_users_with_ephemeral_notice():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    assert isinstance(bot.tree, GrouchiCommandTree)

    expires_at = datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )

    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = _make_guild()
    interaction.user = _make_member(user_id=222)
    interaction.type = discord.InteractionType.application_command
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.send_message = AsyncMock()
    interaction.response.autocomplete = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    # Allowed when not timed out
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)):
        assert await bot.tree.interaction_check(interaction) is True

    # Blocked when timed out -> raises UserTimedOutAppError and on_error sends ephemeral response
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        try:
            await bot.tree.interaction_check(interaction)
            raise AssertionError("Expected UserTimedOutAppError")
        except UserTimedOutAppError as err:
            await bot.tree.on_error(interaction, err)

    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Followup path if response was already done
    interaction.response.is_done.return_value = True
    await bot.tree.on_error(interaction, UserTimedOutAppError(expires_at=expires_at))
    interaction.followup.send.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Autocomplete returns empty choices cleanly without raising
    interaction.type = discord.InteractionType.autocomplete
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        assert await bot.tree.interaction_check(interaction) is False
    interaction.response.autocomplete.assert_awaited_once_with([])

    # Uncached guild falls back to interaction.guild_id; DM (both None) passes guild_id=None
    interaction.type = discord.InteractionType.application_command
    interaction.guild = None
    interaction.guild_id = 111
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)) as mock_fetch:
        try:
            await bot.tree.interaction_check(interaction)
            raise AssertionError("Expected UserTimedOutAppError")
        except UserTimedOutAppError:
            pass
    mock_fetch.assert_awaited_once_with(db=bot.db, guild_id=111, user_id=222)

    interaction.guild_id = None
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)) as mock_fetch:
        assert await bot.tree.interaction_check(interaction) is True
    mock_fetch.assert_awaited_once_with(db=bot.db, guild_id=None, user_id=222)

    # Non-timeout AppCommandError delegates to super().on_error
    with patch.object(app_commands.CommandTree, "on_error", new=AsyncMock()) as mock_super_on_error:
        other_app_err = app_commands.CheckFailure("other")
        await bot.tree.on_error(interaction, other_app_err)
        mock_super_on_error.assert_awaited_once_with(interaction, other_app_err)


async def test_give_fame_button_blocks_timed_out_user_ephemerally():
    mock_db = MagicMock()
    button = GiveFameButton(
        db=mock_db,
        card_id="0123456789abcdef0123456789abcdef",
        actor_id=444,
        target_ids=[333],
    )

    expires_at = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="999",
        expires_at=expires_at,
    )

    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = _make_guild()
    interaction.user = _make_member(user_id=222)
    interaction.message = MagicMock(id=555, created_at=datetime.now(UTC))
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    with (
        patch("services.fame.actions.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await button.callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )
    mock_modify.assert_not_awaited()


async def test_reaction_fame_ignores_timed_out_reactor_silently():
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    bot.user = MagicMock(id=999999)
    cog = FameCog(bot)

    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.guild_id = 111
    payload.user_id = 222
    payload.message_author_id = 333
    payload.message_id = discord.utils.time_snowflake(datetime.now(UTC))
    payload.member = _make_member(user_id=222)
    payload.emoji = MagicMock()
    payload.emoji.id = None
    payload.emoji.name = "⭐"

    config = ServerConfig(server_id="111", fame_emoji_id="⭐")
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="999",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    with (
        patch("services.fame.reactions.get_server_config", new=AsyncMock(return_value=config)),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_modify,
    ):
        await cog.on_raw_reaction_add(payload)

    mock_modify.assert_not_awaited()


async def test_config_panel_controls_and_reaction_picker_block_timed_out_admin():
    guild = _make_guild()
    admin = _make_member(user_id=222, roles=[999])
    expires_at = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )

    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = admin
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()

    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        result = await authorize_admin_config(
            interaction=interaction,
            author_id=222,
            db=MagicMock(),
        )
    assert result is None
    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    interaction.response.send_message.reset_mock()
    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        assert (
            await authorize_admin_interaction(
                interaction=interaction,
                author_id=222,
                db=MagicMock(),
            )
            is False
        )
    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Also verify reaction picker exits if admin gets timed out mid-pick
    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    mock_bot = MagicMock(spec=discord.Client)
    view = ConfigEditView(db=MagicMock(), author_id=222, config=config, guild=guild, bot=mock_bot)
    view.message = MagicMock(spec=discord.Message)
    view.message.id = 888
    view.message.edit = AsyncMock()
    view.message.remove_reaction = AsyncMock()
    view.pending_emoji_field = "fame"

    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.message_id = 888
    payload.user_id = 222
    payload.emoji = MagicMock(id=None, name="⭐")
    payload.member = admin

    mock_bot.wait_for = AsyncMock(return_value=payload)

    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.config.actions.set_fame_emojis", new=AsyncMock()) as mock_save_emojis,
    ):
        await view._wait_for_emoji_reaction(bot=mock_bot, field="fame", session_id=0)

    mock_save_emojis.assert_not_awaited()
    assert view.is_picking_emoji is False
    view.message.edit.assert_awaited_once()

    # Cancel (emoji picker), Done, and Reset Cancel also block timed-out admin without mutating views
    def make_button_interaction() -> MagicMock:
        btn_interaction = MagicMock(spec=discord.Interaction)
        btn_interaction.guild = guild
        btn_interaction.user = admin
        btn_interaction.client = MagicMock(db=MagicMock())
        btn_interaction.response = MagicMock()
        btn_interaction.response.send_message = AsyncMock()
        btn_interaction.response.edit_message = AsyncMock()
        return btn_interaction

    picker_view = ConfigEditView(db=MagicMock(), author_id=222, config=config, guild=guild, bot=mock_bot)
    picker_view.pending_emoji_field = "fame"
    picker_view.render_picker_layout(field="fame", guild=guild)
    editor_view = ConfigEditView(db=MagicMock(), author_id=222, config=config, guild=guild, bot=mock_bot)
    reset_view = ConfigResetConfirmView(db=MagicMock(), author_id=222, config=config, guild=guild)

    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        cancel_pick_interaction = make_button_interaction()
        await picker_view.cancel_emoji_button.callback(cancel_pick_interaction)
        assert picker_view.pending_emoji_field == "fame"
        cancel_pick_interaction.response.edit_message.assert_not_awaited()
        cancel_pick_interaction.response.send_message.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

        done_interaction = make_button_interaction()
        await editor_view.done_button.callback(done_interaction)
        assert editor_view.done_button.disabled is False
        assert editor_view.is_finished() is False
        done_interaction.response.edit_message.assert_not_awaited()
        done_interaction.response.send_message.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

        cancel_reset_interaction = make_button_interaction()
        await reset_view.cancel_button.callback(cancel_reset_interaction)
        assert reset_view.cancel_button.disabled is False
        assert reset_view.is_finished() is False
        cancel_reset_interaction.response.edit_message.assert_not_awaited()
        cancel_reset_interaction.response.send_message.assert_awaited_once_with(
            format_timeout_notice(expires_at=expires_at),
            ephemeral=True,
        )

    # Non-saving Cancel/Done controls succeed when user is not timed out
    ok_interaction = make_button_interaction()
    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)):
        assert await authorize_caller_interaction(interaction=ok_interaction, author_id=222, db=MagicMock()) is True


async def test_timeout_list_pagination_blocks_timed_out_caller():
    guild = _make_guild()
    admin = _make_member(user_id=222, roles=[999])
    expires_at = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )
    timeouts = [
        UserTimeout(
            server_id="111",
            user_id=str(100000000000000000 + idx),
            moderator_id="333",
            expires_at=expires_at + timedelta(minutes=idx),
        )
        for idx in range(12)
    ]

    view = TimeoutListView(
        db=MagicMock(),
        author_id=admin.id,
        timeouts=timeouts,
        embed_color=0x00FFFF,
    )
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.user = admin
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()

    with patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        await view.next_button.callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )
    interaction.response.edit_message.assert_not_awaited()
    assert view.page == 0


async def test_profile_cog_and_error_fallbacks_handle_timeouts_and_http_errors():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ProfileCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    guild = _make_guild()
    timed_out_admin = _make_member(user_id=222, roles=[999])
    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    active_timeout = UserTimeout(
        server_id="111",
        user_id="222",
        moderator_id="333",
        expires_at=expires_at,
    )

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = timed_out_admin
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # Profile mention commands are blocked by global timeout check before loading config
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)),
        patch("services.common.get_server_config", new=AsyncMock()) as mock_profile_cfg,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> profile set nick NewNick"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == format_timeout_notice(expires_at=expires_at)

    mock_profile_cfg.assert_not_awaited()

    # HTTPException during _send_timeout_reply is caught cleanly
    ctx = MagicMock(spec=commands.Context)
    ctx.channel = MagicMock(id=555)
    ctx.reply = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "send failed"))
    await bot.on_command_error(ctx, UserTimedOutCommandError(expires_at=expires_at))

    # CommandNotFound falls back to unknown-command reply when user is not timed out
    not_found_ctx = MagicMock(spec=commands.Context)
    not_found_ctx.invoked_with = "unknowncmd"
    not_found_ctx.guild = guild
    not_found_ctx.author = timed_out_admin
    not_found_ctx.channel = MagicMock(id=555)
    not_found_ctx.reply = AsyncMock()
    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)):
        await bot.on_command_error(not_found_ctx, commands.CommandNotFound("not found"))
    assert not_found_ctx.reply.await_args.args[0] == 'No command called "unknowncmd" found.'

    # Blank invoked_with in CommandNotFound returns silently without replying
    blank_ctx = MagicMock(spec=commands.Context)
    blank_ctx.invoked_with = "   "
    blank_ctx.reply = AsyncMock()
    await bot.on_command_error(blank_ctx, commands.CommandNotFound("blank"))
    blank_ctx.reply.assert_not_awaited()

    # GrouchiCommandTree swallows HTTPException cleanly on autocomplete and ephemeral error responses
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = guild
    interaction.user = timed_out_admin
    interaction.type = discord.InteractionType.autocomplete
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=False)
    interaction.response.autocomplete = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=400), "expired"))
    interaction.response.send_message = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=400), "expired"))

    with patch("bot.fetch_active_timeout", new=AsyncMock(return_value=active_timeout)):
        assert await bot.tree.interaction_check(interaction) is False
    await bot.tree.on_error(interaction, UserTimedOutAppError(expires_at=expires_at))


async def test_global_fail_closed_timeout_lookup_and_runtime_db_errors():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(TimeCog(bot))
    await bot.add_cog(FameCog(bot))
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = _make_member(user_id=222, roles=[999])

    fame_group = bot.tree.get_command("fame")
    time_cmd = bot.tree.get_command("time")
    assert fame_group is not None and time_cmd is not None

    def make_app_interaction(cmd: app_commands.Command, *, is_autocomplete: bool = False) -> MagicMock:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.client = bot
        interaction.guild = guild
        interaction.user = member
        interaction.command = cmd
        interaction.type = (
            discord.InteractionType.autocomplete if is_autocomplete else discord.InteractionType.application_command
        )
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock()
        interaction.response.autocomplete = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    # When fetch_active_timeout fails at runtime, slash commands and autocomplete fail closed
    lookup_err = TimeoutLookupError("db unreachable")
    with patch("bot.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)):
        err_interaction = make_app_interaction(time_cmd)
        with pytest.raises(DatabaseUnavailableAppError):
            await bot.tree.interaction_check(err_interaction)
        await bot.tree.on_error(err_interaction, DatabaseUnavailableAppError("lookup failed"))
        err_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

        ac_err = make_app_interaction(time_cmd, is_autocomplete=True)
        assert await bot.tree.interaction_check(ac_err) is False
        ac_err.response.autocomplete.assert_awaited_once_with([])

    # Unhandled PyMongoError inside a slash command is caught globally in GrouchiCommandTree.on_error
    invoke_err_interaction = make_app_interaction(fame_group.get_command("check"))
    invoke_err_interaction.response.is_done.return_value = True
    cmd_invoke_err = app_commands.CommandInvokeError(
        fame_group.get_command("check"),
        ServerSelectionTimeoutError("unreachable"),
    )
    await bot.tree.on_error(invoke_err_interaction, cmd_invoke_err)
    invoke_err_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # Mention commands & CommandNotFound fail closed with GENERIC_ERROR on TimeoutLookupError
    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)),
        patch("services.common.get_server_config", new=AsyncMock()) as mock_cfg,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        for content in (
            f"<@{fake_bot_user.id}> config show",
            f"<@{fake_bot_user.id}> unknowncmd",
        ):
            mock_reply.reset_mock()
            await bot.process_commands(make_msg(content))
            await asyncio.sleep(0)
            assert mock_reply.await_args.args[0] == GENERIC_ERROR
            assert mock_reply.await_args.kwargs["mention_author"] is False
    mock_cfg.assert_not_awaited()

    # Direct DatabaseUnavailableCommandError check
    direct_ctx = MagicMock(spec=commands.Context)
    direct_ctx.channel = MagicMock(id=555)
    direct_ctx.reply = AsyncMock()
    await bot.on_command_error(direct_ctx, DatabaseUnavailableCommandError("down"))
    assert direct_ctx.reply.await_args.args[0] == GENERIC_ERROR

    # GiveFameButton fails closed with GENERIC_ERROR on TimeoutLookupError
    button = GiveFameButton(
        db=MagicMock(),
        card_id="0123456789abcdef0123456789abcdef",
        actor_id=444,
        target_ids=[333],
    )
    btn_interaction = MagicMock(spec=discord.Interaction)
    btn_interaction.guild = guild
    btn_interaction.user = member
    btn_interaction.message = MagicMock(id=555, created_at=datetime.now(UTC))
    btn_interaction.response = MagicMock()
    btn_interaction.response.is_done = MagicMock(return_value=False)
    btn_interaction.response.send_message = AsyncMock()
    with (
        patch("services.fame.actions.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)),
        patch("services.fame.actions.modify_users_fame", new=AsyncMock()) as mock_modify,
    ):
        await button.callback(btn_interaction)
    btn_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    mock_modify.assert_not_awaited()

    # Reaction fame fails closed silently on TimeoutLookupError
    fame_cog = FameCog(MagicMock(spec=commands.Bot, db=MagicMock(), user=MagicMock(id=999999)))
    payload = MagicMock(spec=discord.RawReactionActionEvent)
    payload.guild_id = 111
    payload.user_id = 222
    payload.message_author_id = 333
    payload.message_id = discord.utils.time_snowflake(datetime.now(UTC))
    payload.member = member
    payload.emoji = MagicMock(id=None, name="⭐")
    with (
        patch(
            "services.fame.reactions.get_server_config",
            new=AsyncMock(return_value=ServerConfig(server_id="111", fame_emoji_id="⭐")),
        ),
        patch("services.fame.reactions.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)),
        patch("services.fame.reactions.modify_user_fame", new=AsyncMock()) as mock_reaction_modify,
    ):
        await fame_cog.on_raw_reaction_add(payload)
    mock_reaction_modify.assert_not_awaited()

    # views/common.py rejects TimeoutLookupError and PyMongoError with GENERIC_ERROR
    comp_interaction = MagicMock(spec=discord.Interaction)
    comp_interaction.guild = guild
    comp_interaction.user = member
    comp_interaction.response = MagicMock()
    comp_interaction.response.is_done = MagicMock(return_value=False)
    comp_interaction.response.send_message = AsyncMock()

    with patch("views.common.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)):
        assert await authorize_caller_interaction(interaction=comp_interaction, author_id=222, db=MagicMock()) is False
    comp_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    comp_interaction.response.send_message.reset_mock()
    expected_cfg = ServerConfig(server_id="111", admin_role_ids=["999"])
    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=expected_cfg)),
    ):
        assert await authorize_admin_config(interaction=comp_interaction, author_id=222, db=MagicMock()) == expected_cfg
        assert await authorize_admin_interaction(interaction=comp_interaction, author_id=222, db=MagicMock()) is True
    comp_interaction.response.send_message.assert_not_awaited()

    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))),
    ):
        assert await authorize_admin_config(interaction=comp_interaction, author_id=222, db=MagicMock()) is None
    comp_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    comp_interaction.response.send_message.reset_mock()
    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))),
    ):
        assert await authorize_admin_interaction(interaction=comp_interaction, author_id=222, db=MagicMock()) is False
    comp_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)

    # ConfigEditView emoji reaction picker exits with GENERIC_ERROR on TimeoutLookupError
    mock_bot = MagicMock(spec=discord.Client)
    editor_view = ConfigEditView(
        db=MagicMock(),
        author_id=222,
        config=ServerConfig(server_id="111", admin_role_ids=["999"]),
        guild=guild,
        bot=mock_bot,
    )
    editor_view.message = MagicMock(spec=discord.Message, id=888)
    editor_view.message.edit = AsyncMock()
    editor_view.message.remove_reaction = AsyncMock()
    editor_view.pending_emoji_field = "fame"
    reaction_payload = MagicMock(
        spec=discord.RawReactionActionEvent,
        message_id=888,
        user_id=222,
        emoji=MagicMock(id=None, name="⭐"),
        member=member,
    )
    mock_bot.wait_for = AsyncMock(return_value=reaction_payload)
    with (
        patch("services.config.actions.fetch_active_timeout", new=AsyncMock(side_effect=lookup_err)),
        patch("services.config.actions.set_fame_emojis", new=AsyncMock()) as mock_save_emojis,
    ):
        await editor_view._wait_for_emoji_reaction(bot=mock_bot, field="fame", session_id=0)
    mock_save_emojis.assert_not_awaited()
    assert editor_view.is_picking_emoji is False
    editor_view.message.edit.assert_awaited_once()


async def test_config_mutation_errors_route_through_db_classification_and_safe_reply():
    guild = _make_guild()
    admin = _make_member(user_id=222, roles=[999])
    admin.guild_permissions = discord.Permissions(moderate_members=True)
    config = ServerConfig(server_id="111", admin_role_ids=["999"], fame_emoji_id="⭐")
    db_exc = ServerSelectionTimeoutError("unreachable")
    non_db_exc = ValueError("unexpected state")

    assert sanitize_db_error_message(err=db_exc, fallback=CONFIG_SAVE_ERROR) == GENERIC_ERROR
    assert sanitize_db_error_message(err=non_db_exc, fallback=CONFIG_SAVE_ERROR) == CONFIG_SAVE_ERROR

    def make_interaction(*, send_exc: Exception | None = None) -> MagicMock:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user = admin
        interaction.client = MagicMock(db=MagicMock())
        interaction.response = MagicMock()
        interaction.response.is_done = MagicMock(return_value=False)
        interaction.response.send_message = AsyncMock(side_effect=send_exc) if send_exc is not None else AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    mock_bot = MagicMock(spec=discord.Client)
    view = ConfigEditView(db=MagicMock(), author_id=222, config=config, guild=guild, bot=mock_bot)

    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        # EmbedColorSelect DB error -> GENERIC_ERROR; non-DB error -> CONFIG_SAVE_ERROR; HTTPException -> caught
        view.color_select._values = ["blue"]
        color_db_interaction = make_interaction()
        with patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=db_exc)):
            await view.color_select.callback(color_db_interaction)
        color_db_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        color_db_interaction.response.edit_message.assert_not_awaited()

        color_non_db_interaction = make_interaction()
        with patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=non_db_exc)):
            await view.color_select.callback(color_non_db_interaction)
        color_non_db_interaction.response.send_message.assert_awaited_once_with(CONFIG_SAVE_ERROR, ephemeral=True)

        http_exc = discord.HTTPException(MagicMock(status=400), "expired")
        color_http_fail = make_interaction(send_exc=http_exc)
        with patch("services.config.actions.set_embed_color", new=AsyncMock(side_effect=db_exc)):
            await view.color_select.callback(color_http_fail)

        # AdminRolesSelect DB error -> GENERIC_ERROR
        role = MagicMock(spec=discord.Role, id=999)
        role.is_default = MagicMock(return_value=False)
        view.roles_select._values = [role]
        roles_interaction = make_interaction()
        with patch("services.config.actions.set_admin_roles", new=AsyncMock(side_effect=db_exc)):
            await view.roles_select.callback(roles_interaction)
        roles_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        roles_interaction.response.edit_message.assert_not_awaited()

        # ClearPendingEmojiButton DB error -> GENERIC_ERROR
        view.pending_emoji_field = "fame"
        view.render_picker_layout(field="fame", guild=guild)
        clear_interaction = make_interaction()
        with patch("services.config.actions.set_fame_emojis", new=AsyncMock(side_effect=db_exc)):
            await view.clear_emoji_button.callback(clear_interaction)
        clear_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        clear_interaction.response.edit_message.assert_not_awaited()

        # ConfigResetConfirmView confirm button DB error -> GENERIC_ERROR; non-DB error -> CONFIG_SAVE_ERROR
        on_confirmed = AsyncMock()
        reset_view = ConfigResetConfirmView(
            db=MagicMock(),
            author_id=222,
            config=config,
            guild=guild,
            on_confirmed=on_confirmed,
        )
        reset_db_interaction = make_interaction()
        with patch("services.config.actions.upsert_server_config", new=AsyncMock(side_effect=db_exc)):
            await reset_view.confirm_button.callback(reset_db_interaction)
        reset_db_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
        reset_db_interaction.response.edit_message.assert_not_awaited()
        on_confirmed.assert_not_awaited()

        reset_non_db_interaction = make_interaction()
        with patch("services.config.actions.upsert_server_config", new=AsyncMock(side_effect=non_db_exc)):
            await reset_view.confirm_button.callback(reset_non_db_interaction)
        reset_non_db_interaction.response.send_message.assert_awaited_once_with(CONFIG_SAVE_ERROR, ephemeral=True)

    # ConfigEditView emoji reaction save classifies DB vs non-DB errors consistently
    for save_exc, expected_note in ((db_exc, GENERIC_ERROR), (non_db_exc, CONFIG_SAVE_ERROR)):
        picker_view = ConfigEditView(
            db=MagicMock(),
            author_id=222,
            config=config,
            guild=guild,
            bot=mock_bot,
            reaction_timeout=0.5,
        )
        picker_view.message = MagicMock(spec=discord.Message, id=888)
        picker_view.message.edit = AsyncMock()
        picker_view.message.remove_reaction = AsyncMock()
        picker_view.pending_emoji_field = "fame"
        emoji_mock = MagicMock(id=None)
        emoji_mock.name = "🔥"
        reaction_payload = MagicMock(
            spec=discord.RawReactionActionEvent,
            message_id=888,
            user_id=222,
            emoji=emoji_mock,
            member=admin,
        )
        mock_bot.wait_for = AsyncMock(return_value=reaction_payload)
        with (
            patch("services.config.actions.fetch_active_timeout", new=AsyncMock(return_value=None)),
            patch("services.common.get_server_config", new=AsyncMock(return_value=config)),
            patch("services.config.actions.set_fame_emojis", new=AsyncMock(side_effect=save_exc)),
        ):
            await picker_view._wait_for_emoji_reaction(bot=mock_bot, field="fame", session_id=0)
        assert picker_view.is_picking_emoji is False
        edited_view = picker_view.message.edit.await_args.kwargs["view"]
        rendered_texts = [
            child.content for child in edited_view.container.children if isinstance(child, discord.ui.TextDisplay)
        ]
        assert any(expected_note in text for text in rendered_texts)
