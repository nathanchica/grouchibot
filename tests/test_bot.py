import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord import app_commands
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

import bot as bot_module
from bot import (
    COMMAND_EDIT_MAX_AGE,
    MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH,
    RESTRICTED_REPLY_DELETE_AFTER_SECONDS,
    DatabaseUnavailableAppError,
    DatabaseUnavailableCommandError,
    GrouchiBot,
    GrouchiCommandTree,
    UserRestrictedAppError,
    UserRestrictedCommandError,
)
from cogs.config import ConfigCog
from cogs.help import HelpCog
from db.errors import AccessCheckLookupError
from db.models import ServerConfig
from handlers.common import mark_mention_command_succeeded
from services.common import UserAccessRestriction
from utils.constants import GENERIC_ERROR
from utils.idempotency import IdempotencyGuard
from views.common import BLOCKED_ROLE_NOTICE, format_restriction_notice, format_timeout_notice


def _make_interaction(
    *,
    bot: GrouchiBot,
    guild: MagicMock | None = None,
    guild_id: int | None = None,
    user_id: int = 222,
    interaction_type: discord.InteractionType = discord.InteractionType.application_command,
    command: app_commands.Command | None = None,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild = guild
    interaction.guild_id = guild_id
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.type = interaction_type
    interaction.command = command
    interaction.response = MagicMock()
    interaction.response.is_done = MagicMock(return_value=response_done)
    interaction.response.send_message = AsyncMock()
    interaction.response.autocomplete = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _make_timeout_restriction(*, expires_at: datetime | None = None) -> UserAccessRestriction:
    return UserAccessRestriction(
        reason="timeout",
        expires_at=expires_at or datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC),
    )


def _make_blocked_role_restriction() -> UserAccessRestriction:
    return UserAccessRestriction(reason="blocked_role")


def _make_guild(*, guild_id: int = 111) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    return guild


def _make_context(
    *,
    guild: MagicMock | None = None,
    author_id: int | None = 222,
    invoked_with: object = "unknowncmd",
) -> MagicMock:
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    if author_id is None:
        ctx.author = None
    else:
        ctx.author = MagicMock(spec=discord.Member)
        ctx.author.id = author_id
    ctx.channel = MagicMock(id=555)
    ctx.command = None
    ctx.invoked_with = invoked_with
    ctx.reply = AsyncMock()
    return ctx


def test_grouchibot_initialization_configures_tree_and_global_check():
    bot = GrouchiBot(connect_db=False)

    assert isinstance(bot.tree, GrouchiCommandTree)
    assert bot.help_command is None
    assert bot.strip_after_prefix is True
    assert bot.case_insensitive is True
    assert bot.db is None
    assert bot.connect_db is False
    assert isinstance(bot.mention_idempotency, IdempotencyGuard)
    assert bot._check_user_access in bot._checks


@pytest.mark.parametrize(
    ("guild_id_attr", "raw_guild_id", "expected"),
    [
        (111, 999, 111),
        (None, 222, 222),
        (None, True, None),
        (None, "222", None),
        (None, None, None),
    ],
)
def test_command_tree_resolve_guild_id(guild_id_attr: int | None, raw_guild_id: object, expected: int | None):
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id_attr is None:
        interaction.guild = None
    else:
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.id = guild_id_attr
    interaction.guild_id = raw_guild_id

    assert GrouchiCommandTree._resolve_guild_id(interaction) == expected


async def test_command_tree_interaction_check_allows_blocks_and_handles_autocomplete():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    guild = _make_guild()
    timeout_restriction = _make_timeout_restriction()
    blocked_restriction = _make_blocked_role_restriction()

    # Allowed when unrestricted
    app_interaction = _make_interaction(bot=bot, guild=guild, user_id=222)
    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_fetch:
        assert await bot.tree.interaction_check(app_interaction) is True
    mock_fetch.assert_awaited_once_with(db=bot.db, guild_id=111, guild=guild, user=app_interaction.user)

    # Uncached guild falls back to guild_id; DM passes guild_id=None
    dm_interaction = _make_interaction(bot=bot, guild=None, guild_id=None, user_id=222)
    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_fetch:
        assert await bot.tree.interaction_check(dm_interaction) is True
    mock_fetch.assert_awaited_once_with(db=bot.db, guild_id=None, guild=None, user=dm_interaction.user)

    # Timed out application command raises UserRestrictedAppError (also resolves guild via bot.get_guild when uncached)
    uncached_guild = _make_guild(guild_id=333)
    uncached_interaction = _make_interaction(bot=bot, guild=None, guild_id=333, user_id=222)
    with (
        patch.object(bot, "get_guild", return_value=uncached_guild),
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=timeout_restriction)) as mock_fetch,
        pytest.raises(UserRestrictedAppError) as exc_info,
    ):
        await bot.tree.interaction_check(uncached_interaction)
    assert exc_info.value.restriction == timeout_restriction
    mock_fetch.assert_awaited_once_with(
        db=bot.db,
        guild_id=333,
        guild=uncached_guild,
        user=uncached_interaction.user,
    )

    # Blocked-role application command raises UserRestrictedAppError
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedAppError) as blocked_exc_info,
    ):
        await bot.tree.interaction_check(app_interaction)
    assert blocked_exc_info.value.restriction == blocked_restriction

    # Restricted autocomplete (timeout or blocked role) responds with empty list and returns False
    for restriction in (timeout_restriction, blocked_restriction):
        ac_interaction = _make_interaction(
            bot=bot,
            guild=guild,
            interaction_type=discord.InteractionType.autocomplete,
        )
        with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=restriction)):
            assert await bot.tree.interaction_check(ac_interaction) is False
        ac_interaction.response.autocomplete.assert_awaited_once_with([])

    ac_http_err = _make_interaction(
        bot=bot,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    ac_http_err.response.autocomplete = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=400), "expired"))
    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=timeout_restriction)):
        assert await bot.tree.interaction_check(ac_http_err) is False

    # Lookup error fails closed: DatabaseUnavailableAppError for commands, empty list for autocomplete
    lookup_err = AccessCheckLookupError("db down")
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(side_effect=lookup_err)),
        pytest.raises(DatabaseUnavailableAppError),
    ):
        await bot.tree.interaction_check(app_interaction)

    ac_err_interaction = _make_interaction(
        bot=bot,
        guild=guild,
        interaction_type=discord.InteractionType.autocomplete,
    )
    with patch("bot.get_user_access_restriction", new=AsyncMock(side_effect=lookup_err)):
        assert await bot.tree.interaction_check(ac_err_interaction) is False
    ac_err_interaction.response.autocomplete.assert_awaited_once_with([])


async def test_command_tree_on_error_routes_restrictions_db_errors_and_other_errors(caplog: pytest.LogCaptureFixture):
    bot = GrouchiBot(connect_db=False)
    guild = _make_guild()
    expires_at = datetime(2026, 12, 1, 15, 30, 0, tzinfo=UTC)
    timeout_restriction = _make_timeout_restriction(expires_at=expires_at)
    blocked_restriction = _make_blocked_role_restriction()

    # Timeout error before response.is_done() -> ephemeral response
    interaction = _make_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(interaction, UserRestrictedAppError(restriction=timeout_restriction))
    interaction.response.send_message.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # Blocked role error before response.is_done() -> ephemeral blocked-role notice
    blocked_interaction = _make_interaction(bot=bot, guild=guild, response_done=False)
    await bot.tree.on_error(blocked_interaction, UserRestrictedAppError(restriction=blocked_restriction))
    blocked_interaction.response.send_message.assert_awaited_once_with(
        BLOCKED_ROLE_NOTICE,
        ephemeral=True,
    )

    # Restriction error after response.is_done() -> followup
    done_interaction = _make_interaction(bot=bot, guild=guild, response_done=True)
    await bot.tree.on_error(done_interaction, UserRestrictedAppError(restriction=timeout_restriction))
    done_interaction.followup.send.assert_awaited_once_with(
        format_timeout_notice(expires_at=expires_at),
        ephemeral=True,
    )

    # DatabaseUnavailableAppError -> generic ephemeral error without extra traceback log
    db_unavail_interaction = _make_interaction(bot=bot, guild=guild)
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.tree.on_error(db_unavail_interaction, DatabaseUnavailableAppError("lookup failed"))
    db_unavail_interaction.response.send_message.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert caplog.records == []

    # Wrapped DB error -> logs exception + generic ephemeral error
    cmd = MagicMock(spec=app_commands.Command)
    cmd.name = "check"
    cmd.qualified_name = "fame check"
    invoke_interaction = _make_interaction(bot=bot, guild=guild, command=cmd, response_done=True)
    invoke_err = app_commands.CommandInvokeError(cmd, ServerSelectionTimeoutError("unreachable"))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.tree.on_error(invoke_interaction, invoke_err)
    invoke_interaction.followup.send.assert_awaited_once_with(GENERIC_ERROR, ephemeral=True)
    assert any("Database error during app command 'fame check' in server 111" in rec.message for rec in caplog.records)

    # Other app errors delegate to super().on_error
    other_interaction = _make_interaction(bot=bot, guild=guild)
    other_err = app_commands.CheckFailure("other")
    with patch.object(app_commands.CommandTree, "on_error", new=AsyncMock()) as mock_super:
        await bot.tree.on_error(other_interaction, other_err)
    mock_super.assert_awaited_once_with(other_interaction, other_err)


async def test_check_user_access_paths():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()

    # Missing guild or author skips DB lookup
    with patch("bot.get_user_access_restriction", new=AsyncMock()) as mock_fetch:
        assert await bot._check_user_access(_make_context(guild=None, author_id=222)) is True
        assert await bot._check_user_access(_make_context(guild=_make_guild(), author_id=None)) is True
    mock_fetch.assert_not_awaited()

    guild = _make_guild()
    ctx = _make_context(guild=guild, author_id=222)

    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_fetch:
        assert await bot._check_user_access(ctx) is True
    mock_fetch.assert_awaited_once_with(db=bot.db, guild_id=111, guild=guild, user=ctx.author)

    timeout_restriction = _make_timeout_restriction()
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=timeout_restriction)),
        pytest.raises(UserRestrictedCommandError) as exc_info,
    ):
        await bot._check_user_access(ctx)
    assert exc_info.value.restriction == timeout_restriction

    blocked_restriction = _make_blocked_role_restriction()
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=blocked_restriction)),
        pytest.raises(UserRestrictedCommandError) as blocked_exc,
    ):
        await bot._check_user_access(ctx)
    assert blocked_exc.value.restriction == blocked_restriction

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(side_effect=AccessCheckLookupError("db down"))),
        pytest.raises(DatabaseUnavailableCommandError),
    ):
        await bot._check_user_access(ctx)


async def test_setup_hook_connect_db_false_loads_only_non_private_py_cogs():
    bot = GrouchiBot(connect_db=False)

    with (
        patch("bot.get_database") as mock_get_db,
        patch("bot.ping_database") as mock_ping,
        patch("bot.init_db") as mock_init_db,
        patch("bot.os.listdir", return_value=["_admin.py", "README.md", "config.py", "fame.py"]),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot.setup_hook()

    mock_get_db.assert_not_called()
    mock_ping.assert_not_called()
    mock_init_db.assert_not_awaited()
    assert bot.db is None
    assert [call.args[0] for call in mock_load_ext.await_args_list] == ["cogs.config", "cogs.fame"]


async def test_setup_hook_connect_db_true_validates_mongo_and_propagates_cog_errors():
    bot = GrouchiBot(connect_db=True)

    # Unconfigured Mongo URI fails fast
    with (
        patch("bot.is_configured_mongo_uri", return_value=False),
        patch("bot.get_database") as mock_get_db,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(ValueError, match="MONGODB_URI is missing or not set"),
    ):
        await bot.setup_hook()
    mock_get_db.assert_not_called()
    mock_load_ext.assert_not_awaited()
    assert bot.db is None

    # Ping failure resets db and aborts cog loading
    fake_db = MagicMock()
    with (
        patch("bot.is_configured_mongo_uri", return_value=True),
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(side_effect=RuntimeError("ping failed"))),
        patch("bot.init_db", new=AsyncMock()) as mock_init_db,
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="ping failed"),
    ):
        await bot.setup_hook()
    mock_init_db.assert_not_awaited()
    mock_load_ext.assert_not_awaited()
    assert bot.db is None

    # init_db failure resets db and aborts cog loading
    with (
        patch("bot.is_configured_mongo_uri", return_value=True),
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(return_value=True)),
        patch("bot.init_db", new=AsyncMock(side_effect=RuntimeError("init failed"))),
        patch.object(bot, "load_extension", new=AsyncMock()) as mock_load_ext,
        pytest.raises(RuntimeError, match="init failed"),
    ):
        await bot.setup_hook()
    mock_load_ext.assert_not_awaited()
    assert bot.db is None

    # Cog load failure propagates
    with (
        patch("bot.is_configured_mongo_uri", return_value=True),
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(return_value=True)),
        patch("bot.init_db", new=AsyncMock()),
        patch("bot.os.listdir", return_value=["config.py"]),
        patch.object(bot, "load_extension", new=AsyncMock(side_effect=RuntimeError("bad cog"))),
        pytest.raises(RuntimeError, match="bad cog"),
    ):
        await bot.setup_hook()


async def test_setup_hook_and_close_manage_db_lifecycle():
    fake_db = MagicMock()
    fake_db.name = "grouchibot"

    bot_with_db = GrouchiBot(connect_db=True)
    with (
        patch("bot.is_configured_mongo_uri", return_value=True),
        patch("bot.get_database", return_value=fake_db),
        patch("bot.ping_database", new=AsyncMock(return_value=True)) as mock_ping,
        patch("bot.init_db", new=AsyncMock()) as mock_init_db,
        patch("bot.os.listdir", return_value=["time.py"]),
        patch.object(bot_with_db, "load_extension", new=AsyncMock()) as mock_load_ext,
    ):
        await bot_with_db.setup_hook()
    mock_ping.assert_awaited_once_with(fake_db)
    mock_init_db.assert_awaited_once_with(fake_db)
    mock_load_ext.assert_awaited_once_with("cogs.time")
    assert bot_with_db.db is fake_db

    with patch("bot.close_mongo_client", new=AsyncMock()) as mock_close_mongo:
        await bot_with_db.close()
    mock_close_mongo.assert_awaited_once_with()
    assert bot_with_db.db is None

    bot_no_db = GrouchiBot(connect_db=False)
    bot_no_db.db = fake_db
    with patch("bot.close_mongo_client", new=AsyncMock()) as mock_close_mongo:
        await bot_no_db.close()
    mock_close_mongo.assert_not_awaited()
    assert bot_no_db.db is None


async def test_on_message_edit_filters_bots_unchanged_stale_and_processes_recent_edits():
    bot = GrouchiBot(connect_db=False)

    def make_msg(
        *,
        content: str = "hi",
        attachment_ids: tuple[int, ...] = (),
        created_at: datetime | None = None,
        is_bot: bool = False,
    ) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = MagicMock(spec=discord.Member)
        msg.author.bot = is_bot
        msg.attachments = [MagicMock(id=att_id) for att_id in attachment_ids]
        msg.created_at = created_at if created_at is not None else datetime.now(UTC)
        return msg

    with patch.object(bot, "process_commands", new=AsyncMock()) as mock_process:
        # Bot edits ignored
        await bot.on_message_edit(make_msg(), make_msg(content="edited", is_bot=True))
        mock_process.assert_not_awaited()

        # Unchanged content & attachments (e.g. embed unfurl) ignored
        await bot.on_message_edit(
            make_msg(content="same", attachment_ids=(1, 2)),
            make_msg(content="same", attachment_ids=(1, 2)),
        )
        mock_process.assert_not_awaited()

        # Stale edit (> COMMAND_EDIT_MAX_AGE) ignored
        stale_time = datetime.now(UTC) - COMMAND_EDIT_MAX_AGE - timedelta(seconds=1)
        await bot.on_message_edit(
            make_msg(content="before"),
            make_msg(content="after", created_at=stale_time),
        )
        mock_process.assert_not_awaited()

        # Recent content edit re-processed
        edited = make_msg(content="after", created_at=datetime.now(UTC) - timedelta(minutes=5))
        await bot.on_message_edit(make_msg(content="before"), edited)
        mock_process.assert_awaited_once_with(edited)

        # Naive UTC timestamp within 15 minutes and attachment change re-processed
        mock_process.reset_mock()
        naive_recent = (datetime.now(UTC) - timedelta(minutes=2)).replace(tzinfo=None)
        att_changed = make_msg(content="same", attachment_ids=(99,), created_at=naive_recent)
        await bot.on_message_edit(make_msg(content="same", attachment_ids=()), att_changed)
        mock_process.assert_awaited_once_with(att_changed)


async def test_on_command_error_handles_timeouts_db_errors_command_not_found_and_fallback(
    caplog: pytest.LogCaptureFixture,
):
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    guild = _make_guild()
    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)

    # UserRestrictedCommandError -> non-pinging auto-deleting notice (timeout & blocked role)
    timeout_restriction = _make_timeout_restriction(expires_at=expires_at)
    timeout_ctx = _make_context(guild=guild)
    await bot.on_command_error(timeout_ctx, UserRestrictedCommandError(restriction=timeout_restriction))
    timeout_ctx.reply.assert_awaited_once()
    assert timeout_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timeout_ctx.reply.await_args.kwargs["mention_author"] is False
    assert timeout_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    blocked_restriction = _make_blocked_role_restriction()
    blocked_ctx = _make_context(guild=guild)
    await bot.on_command_error(blocked_ctx, UserRestrictedCommandError(restriction=blocked_restriction))
    assert blocked_ctx.reply.await_args.args == (BLOCKED_ROLE_NOTICE,)
    assert blocked_ctx.reply.await_args.kwargs["mention_author"] is False
    assert blocked_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # DatabaseUnavailableCommandError -> generic error without extra traceback log
    db_unavail_ctx = _make_context(guild=guild)
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.on_command_error(db_unavail_ctx, DatabaseUnavailableCommandError("down"))
    assert db_unavail_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert caplog.records == []

    # Wrapped DB error -> logs exception and replies generic error
    cmd_ctx = _make_context(guild=guild)
    cmd_ctx.command = MagicMock(qualified_name="config show")
    invoke_err = commands.CommandInvokeError(ServerSelectionTimeoutError("unreachable"))
    with caplog.at_level(logging.ERROR, logger="grouchibot"):
        await bot.on_command_error(cmd_ctx, invoke_err)
    assert cmd_ctx.reply.await_args.args == (GENERIC_ERROR,)
    assert any("Database error during command config show in server 111" in rec.message for rec in caplog.records)

    # CommandNotFound with blank or non-str invoked_with -> silent
    for blank_val in ("", "   ", None):
        blank_ctx = _make_context(guild=guild, invoked_with=blank_val)
        await bot.on_command_error(blank_ctx, commands.CommandNotFound("blank"))
        blank_ctx.reply.assert_not_awaited()

    # CommandNotFound for restricted user (timeout or blocked role) -> restriction reply instead of unknown command
    timed_out_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=timeout_restriction)):
        await bot.on_command_error(timed_out_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert timed_out_nf_ctx.reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    assert timed_out_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    blocked_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
    with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=blocked_restriction)):
        await bot.on_command_error(blocked_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert blocked_nf_ctx.reply.await_args.args == (format_restriction_notice(restriction=blocked_restriction),)
    assert blocked_nf_ctx.reply.await_args.kwargs["delete_after"] == RESTRICTED_REPLY_DELETE_AFTER_SECONDS

    # CommandNotFound when restriction lookup fails -> fails closed with GENERIC_ERROR
    err_nf_ctx = _make_context(guild=guild, invoked_with="unknowncmd")
    with patch("bot.get_user_access_restriction", new=AsyncMock(side_effect=AccessCheckLookupError("db err"))):
        await bot.on_command_error(err_nf_ctx, commands.CommandNotFound("unknowncmd"))
    assert err_nf_ctx.reply.await_args.args == (GENERIC_ERROR,)

    # CommandNotFound when unrestricted -> escapes & truncates command name
    long_cmd = "a" * (MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH + 10)
    for raw_cmd, expected_display in (
        ("  @everyone  ", "@\u200beveryone"),
        (long_cmd, f"{'a' * MAX_UNKNOWN_COMMAND_DISPLAY_LENGTH}..."),
    ):
        nf_ctx = _make_context(guild=guild, invoked_with=raw_cmd)
        with patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)):
            await bot.on_command_error(nf_ctx, commands.CommandNotFound(raw_cmd))
        assert nf_ctx.reply.await_args.args == (f'No command called "{expected_display}" found.',)
        assert nf_ctx.reply.await_args.kwargs["mention_author"] is False

    # CommandNotFound in DM skips restriction lookup and replies directly
    dm_nf_ctx = _make_context(guild=None, invoked_with="test")
    with patch("bot.get_user_access_restriction", new=AsyncMock()) as mock_fetch:
        await bot.on_command_error(dm_nf_ctx, commands.CommandNotFound("test"))
    mock_fetch.assert_not_awaited()
    assert dm_nf_ctx.reply.await_args.args == ('No command called "test" found.',)

    # Other CommandError delegates to super().on_command_error
    other_ctx = _make_context(guild=guild)
    other_err = commands.CheckFailure("other")
    with patch("discord.ext.commands.Bot.on_command_error", new=AsyncMock()) as mock_super:
        await bot.on_command_error(other_ctx, other_err)
    mock_super.assert_awaited_once_with(other_ctx, other_err)


async def test_process_commands_enforces_global_timeout_and_dispatches_on_edit():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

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

    expires_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    timeout = _make_timeout_restriction(expires_at=expires_at)

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=timeout)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)

        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (format_timeout_notice(expires_at=expires_at),)
    mock_show.assert_not_awaited()

    blocked = _make_blocked_role_restriction()
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=blocked)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == (BLOCKED_ROLE_NOTICE,)
    mock_show.assert_not_awaited()

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
    ):
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
    mock_show.assert_awaited_once()


async def test_on_message_edit_with_plain_user_author_enforces_blocked_role_and_fails_closed():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    guild.get_member.return_value = None

    # Simulate Discord MESSAGE_UPDATE omitting `member`: author is a plain discord.User without roles.
    plain_user_author = MagicMock(spec=discord.User)
    plain_user_author.id = 222
    plain_user_author.bot = False

    blocked_member = MagicMock(spec=discord.Member)
    blocked_member.id = 222
    blocked_member.roles = [MagicMock(id=999)]

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = 9500
        msg.content = content
        msg.author = plain_user_author
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    blocked_cfg = ServerConfig(server_id="111", blocked_role_ids=["999"])

    guild.fetch_member = AsyncMock(return_value=blocked_member)
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
    mock_show.assert_not_awaited()
    assert mock_reply.await_args.args == (BLOCKED_ROLE_NOTICE,)

    # Unresolvable member during edit fails closed with GENERIC_ERROR rather than running the command.
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404, reason="Missing"), "missing"))
    with (
        patch("services.common.get_server_config", new=AsyncMock(return_value=blocked_cfg)),
        patch("services.common.get_active_user_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock()) as mock_show,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
    mock_show.assert_not_awaited()
    assert mock_reply.await_args.args == (GENERIC_ERROR,)


async def test_mention_idempotency_allows_retries_until_success_then_deduplicates_edits():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))
    await bot.add_cog(HelpCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int = 9001, msg_guild: MagicMock | None = guild) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = msg_guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # 1. Unknown command does not mark message processed -> editing to bare `config` usage runs.
    # 2. Bare `config` usage does not mark processed -> editing to `config show` succeeds and marks processed.
    # 3. Subsequent edit to `help` or unknown command on same message ID is silently ignored.
    async def succeed_show(*, db, context):
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)) as mock_timeout,
        patch("cogs.config.handle_config_usage", new=AsyncMock()) as mock_usage,
        patch("cogs.config.handle_show_config", new=AsyncMock(side_effect=succeed_show)) as mock_show,
        patch("cogs.help.handle_help", new=AsyncMock()) as mock_help,
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> badcmd"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args == ('No command called "badcmd" found.',)
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> badcmd"),
            make_msg(f"<@{fake_bot_user.id}> config"),
        )
        await asyncio.sleep(0)
        mock_usage.assert_awaited_once()
        assert len(bot.mention_idempotency) == 0

        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config"),
            make_msg(f"<@{fake_bot_user.id}> config show"),
        )
        await asyncio.sleep(0)
        mock_show.assert_awaited_once()
        assert bot.mention_idempotency.contains(("111", "9001")) is True

        mock_timeout.reset_mock()
        mock_reply.reset_mock()
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> config show"),
            make_msg(f"<@{fake_bot_user.id}> help"),
        )
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help"),
            make_msg(f"<@{fake_bot_user.id}> stillbad"),
        )
        await asyncio.sleep(0)
        mock_help.assert_not_awaited()
        mock_timeout.assert_not_awaited()
        mock_reply.assert_not_awaited()

    # Non-command chat edits bypass the lock/cache cleanly.
    await bot.on_message_edit(
        make_msg("hello", message_id=9002),
        make_msg("hello!", message_id=9002),
    )
    assert bot.mention_idempotency.contains(("111", "9002")) is False

    # DM commands track ("dm", message_id) and ignore follow-up edits once succeeded.
    async def succeed_help(*, bot, context):
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.help.handle_help", new=AsyncMock(side_effect=succeed_help)) as mock_help,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None))
        await bot.on_message_edit(
            make_msg(f"<@{fake_bot_user.id}> help", message_id=9003, msg_guild=None),
            make_msg(f"<@{fake_bot_user.id}> help again", message_id=9003, msg_guild=None),
        )
        await asyncio.sleep(0)
    mock_help.assert_awaited_once()
    assert bot.mention_idempotency.contains(("dm", "9003")) is True


async def test_mention_idempotency_serializes_concurrent_invocations_and_leaves_errors_unmarked():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(ConfigCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user
    guild = _make_guild()
    member = MagicMock(spec=discord.Member)
    member.id = 222
    member.bot = False
    member.roles = [MagicMock(id=999)]
    member.guild_permissions = discord.Permissions.none()

    def make_msg(content: str, *, message_id: int) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.id = message_id
        msg.content = content
        msg.author = member
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    # Unhandled DB error leaves message unmarked so editing can retry.
    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch(
            "cogs.config.handle_show_config",
            new=AsyncMock(side_effect=ServerSelectionTimeoutError("db down")),
        ),
        patch.object(commands.Context, "reply", new=AsyncMock()),
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9100))
        await asyncio.sleep(0)
    assert bot.mention_idempotency.contains(("111", "9100")) is False

    # Concurrent edits on the same message_id execute once and deduplicate the second call.
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_show(*, db, context):
        started.set()
        await release.wait()
        mark_mention_command_succeeded(context=context)

    with (
        patch("bot.get_user_access_restriction", new=AsyncMock(return_value=None)),
        patch("cogs.config.handle_show_config", new=AsyncMock(side_effect=slow_show)) as mock_show,
    ):
        t1 = asyncio.create_task(bot.process_commands(make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101)))
        await started.wait()
        t2 = asyncio.create_task(
            bot.on_message_edit(
                make_msg(f"<@{fake_bot_user.id}> config show", message_id=9101),
                make_msg(f"<@{fake_bot_user.id}> config view", message_id=9101),
            )
        )
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2)

    mock_show.assert_awaited_once()
    assert bot.mention_idempotency.contains(("111", "9101")) is True


def test_main_validates_token_and_mongo_uri_before_running(monkeypatch: pytest.MonkeyPatch):
    for bad_token in (None, "", "your_bot_token_here"):
        monkeypatch.setattr(bot_module, "TOKEN", bad_token)
        with (
            patch("bot.is_configured_mongo_uri", return_value=True),
            patch.object(bot_module.bot, "run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            bot_module.main()
        assert exc_info.value.code == 1
        mock_run.assert_not_called()

    monkeypatch.setattr(bot_module, "TOKEN", "valid_discord_token")
    with (
        patch("bot.is_configured_mongo_uri", return_value=False),
        patch.object(bot_module.bot, "run") as mock_run,
        pytest.raises(SystemExit) as exc_info,
    ):
        bot_module.main()
    assert exc_info.value.code == 1
    mock_run.assert_not_called()

    with (
        patch("bot.is_configured_mongo_uri", return_value=True),
        patch.object(bot_module.bot, "run") as mock_run,
    ):
        bot_module.main()
    mock_run.assert_called_once_with("valid_discord_token")
