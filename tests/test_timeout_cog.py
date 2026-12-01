import asyncio
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from bot import GrouchiBot
from cogs.timeout import TIMEOUT_COMMAND_DOCS, TimeoutCog, setup
from db.constants import DEFAULT_EMBED_COLOR, EmbedColor
from db.models import ServerConfig, UserTimeout
from utils.constants import ADMIN_PERMISSION_ERROR, DB_UNAVAILABLE_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR
from utils.timeouts import get_expires_at
from views.common import CALLER_ONLY_CONTROL_ERROR
from views.timeout import TIMEOUT_LIST_PAGE_SIZE, TimeoutListView, build_timeout_list_embed

_DEFAULT = object()

ADMIN_ID = 222000000000000001
TARGET_ID = 333000000000000002
BOT_TARGET_ID = 444000000000000003
SYSTEM_TARGET_ID = 555000000000000004
DEPARTED_ID = 999888777666555444


def _make_role(role_id: int, name: str) -> MagicMock:
    role = MagicMock(spec=discord.Role)
    role.id = role_id
    role.name = name
    return role


def _make_member(
    *,
    user_id: int = ADMIN_ID,
    roles: list[int] | None = None,
    permissions: discord.Permissions | None = None,
    bot: bool = False,
    system: bool = False,
    display_name: str | None = None,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.system = system
    member.display_name = display_name or f"user_{user_id}"
    member.mention = f"<@{user_id}>"
    member.__str__ = lambda self: f"user#{user_id}"
    member.roles = [_make_role(rid, f"Role{rid}") for rid in (roles if roles is not None else [999])]
    member.guild_permissions = permissions if permissions is not None else discord.Permissions.none()
    return member


def _make_guild(*, guild_id: int = 111000000000000001, members: list[MagicMock] | None = None) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.me = MagicMock(spec=discord.Member)
    guild.me.display_name = "grouchibot"
    guild._state = MagicMock()
    guild._state.member_cache_flags = discord.MemberCacheFlags.none()
    member_map = {member.id: member for member in (members or [])}
    guild.get_member = MagicMock(side_effect=lambda mid: member_map.get(mid))
    guild.get_member_named = MagicMock(
        side_effect=lambda name: next((m for m in member_map.values() if m.display_name == name), None)
    )
    guild.query_members = AsyncMock(side_effect=TimeoutError("gateway chunk timeout"))
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))
    return guild


def _make_context(
    *,
    guild: MagicMock | object | None = _DEFAULT,
    author: MagicMock | None = None,
    bot_db: object = _DEFAULT,
    members: list[MagicMock] | None = None,
    intents: discord.Intents | None = None,
) -> tuple[TimeoutCog, MagicMock]:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock() if bot_db is _DEFAULT else bot_db
    bot.intents = intents if intents is not None else discord.Intents.default()
    bot.user = MagicMock(display_name="grouchibot")
    bot.get_user = MagicMock(return_value=None)
    bot.fetch_user = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not found"))

    cog = TimeoutCog(bot)

    resolved_author = author if author is not None else _make_member(user_id=ADMIN_ID, roles=[999])
    resolved_guild = _make_guild(members=members or [resolved_author]) if guild is _DEFAULT else guild

    ctx = MagicMock(spec=commands.Context)
    ctx.bot = bot
    ctx.guild = resolved_guild
    ctx.author = resolved_author
    ctx.channel = MagicMock(spec=discord.TextChannel)
    ctx.message = MagicMock(spec=discord.Message)
    ctx.message.mentions = []
    ctx._state = MagicMock()
    ctx._state._users = {}
    ctx.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return cog, ctx


async def test_setup_registers_timeout_cog():
    bot = MagicMock(spec=commands.Bot)
    bot.add_cog = AsyncMock()
    await setup(bot)
    bot.add_cog.assert_awaited_once()
    assert isinstance(bot.add_cog.await_args.args[0], TimeoutCog)


@pytest.mark.parametrize(
    ("guild", "bot_db", "roles", "expected_error"),
    [
        (None, MagicMock(), [999], GUILD_ONLY_ERROR),
        (_DEFAULT, None, [999], DB_UNAVAILABLE_ERROR),
        (_DEFAULT, MagicMock(), [111], ADMIN_PERMISSION_ERROR),
    ],
)
async def test_timeout_commands_reject_dm_missing_db_and_non_admins(
    guild: MagicMock | object | None,
    bot_db: object,
    roles: list[int],
    expected_error: str,
):
    author = _make_member(user_id=ADMIN_ID, roles=roles)
    cog, ctx = _make_context(guild=guild, bot_db=bot_db, author=author)
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock()) as mock_set,
        patch("cogs.timeout.cancel_user_timeout", new=AsyncMock()) as mock_cancel,
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock()) as mock_list,
    ):
        await cog.timeout_group.callback(cog, ctx, args=f"<@{TARGET_ID}> 15mins")
        assert ctx.reply.await_args.args[0] == expected_error

        ctx.reply.reset_mock()
        await cog.cancel_timeout.callback(cog, ctx, target=f"<@{TARGET_ID}>")
        assert ctx.reply.await_args.args[0] == expected_error

        ctx.reply.reset_mock()
        await cog.list_timeouts.callback(cog, ctx)
        assert ctx.reply.await_args.args[0] == expected_error

    mock_set.assert_not_awaited()
    mock_cancel.assert_not_awaited()
    mock_list.assert_not_awaited()


async def test_timeout_group_bare_displays_usage_embed():
    cog, ctx = _make_context()
    config = ServerConfig(server_id="111000000000000001", embed_color=EmbedColor.BLURPLE, admin_role_ids=["999"])

    with patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)):
        await cog.timeout_group.callback(cog, ctx, args=None)

    embed = ctx.reply.await_args.kwargs["embed"]
    assert embed.title == "timeout"
    assert embed.color.value == EmbedColor.BLURPLE.hex_value
    assert [child.name for child in TIMEOUT_COMMAND_DOCS.children] == ["@user <time>", "cancel", "list"]
    assert any(field.name == "@grouchibot timeout @user <time>" for field in embed.fields)
    assert any(field.name == "@grouchibot timeout cancel @user" for field in embed.fields)
    assert any(field.name == "@grouchibot timeout list" for field in embed.fields)


async def test_timeout_user_success_and_allows_targeting_other_admins():
    admin_caller = _make_member(user_id=ADMIN_ID, roles=[999])
    other_admin = _make_member(user_id=TARGET_ID, roles=[999])
    cog, ctx = _make_context(author=admin_caller, members=[admin_caller, other_admin])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    async def fake_set_user_timeout(*, db, server_id, user_id, moderator_id, expires_at):
        return UserTimeout(
            server_id=server_id,
            user_id=user_id,
            moderator_id=moderator_id,
            expires_at=expires_at,
        )

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock(side_effect=fake_set_user_timeout)) as mock_set,
    ):
        await cog.timeout_group.callback(cog, ctx, args=f"<@{TARGET_ID}> 3 days")

    mock_set.assert_awaited_once()
    save_kwargs = mock_set.await_args.kwargs
    assert save_kwargs["server_id"] == "111000000000000001"
    assert save_kwargs["user_id"] == str(TARGET_ID)
    assert save_kwargs["moderator_id"] == str(ADMIN_ID)
    assert save_kwargs["expires_at"].microsecond == 0
    delta = save_kwargs["expires_at"] - datetime.now(UTC)
    assert timedelta(days=3) - timedelta(seconds=5) <= delta <= timedelta(days=3) + timedelta(seconds=5)

    expected_epoch = int(save_kwargs["expires_at"].timestamp())
    reply_text = ctx.reply.await_args.args[0]
    assert reply_text == f"<@{TARGET_ID}> has been timed out until <t:{expected_epoch}:F>."
    assert ctx.reply.await_args.kwargs["mention_author"] is False
    assert isinstance(ctx.reply.await_args.kwargs["allowed_mentions"], discord.AllowedMentions)


async def test_timeout_user_validation_guards():
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    bot_member = _make_member(user_id=BOT_TARGET_ID, bot=True)
    system_member = _make_member(user_id=SYSTEM_TARGET_ID, system=True)
    regular_member = _make_member(user_id=TARGET_ID, roles=[100])
    cog, ctx = _make_context(author=caller, members=[caller, bot_member, system_member, regular_member])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock()) as mock_set,
    ):
        for args, expected in [
            (f"<@{BOT_TARGET_ID}> 15mins", "cannot time out a bot"),
            (f"<@{SYSTEM_TARGET_ID}> 15mins", "cannot time out a bot"),
            (f"<@{ADMIN_ID}> 15mins", "cannot time out yourself"),
            (f"<@{TARGET_ID}>", "specify a timeout duration"),
            (f"<@{TARGET_ID}> 30s", "at least 1 minute"),
            (f"<@{TARGET_ID}> 6 years", "cannot exceed 5 years"),
            (f"<@{TARGET_ID}> nonsense", "Could not understand duration"),
            ("lsit", "Unknown timeout subcommand or member `lsit`."),
            ("missing_user 15mins", "Could not find server member `missing_user`."),
            ("bad`user 15mins", "Could not find server member `bad'user`."),
            (f"<@{TARGET_ID} 15mins", "Could not find server member"),
            (f"{TARGET_ID}> 15mins", "Could not find server member"),
            ('"unclosed quote 15mins', "Invalid quote formatting"),
        ]:
            ctx.reply.reset_mock()
            await cog.timeout_group.callback(cog, ctx, args=args)
            assert expected in ctx.reply.await_args.args[0]

    mock_set.assert_not_awaited()


async def test_timeout_commands_handle_db_failures_and_missing_db_globally():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(TimeoutCog(bot))

    fake_bot_user = MagicMock(id=777777777777777777)
    bot._connection.user = fake_bot_user

    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    target = _make_member(user_id=TARGET_ID, roles=[100])
    guild = _make_guild(members=[caller, target])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = caller
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    db_exc = ServerSelectionTimeoutError("db unreachable")
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock(side_effect=db_exc)),
        patch("cogs.timeout.cancel_user_timeout", new=AsyncMock(side_effect=db_exc)),
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(side_effect=db_exc)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        for content in (
            f"<@{fake_bot_user.id}> timeout <@{TARGET_ID}> 15mins",
            f"<@{fake_bot_user.id}> timeout cancel <@{TARGET_ID}>",
            f"<@{fake_bot_user.id}> timeout list",
        ):
            mock_reply.reset_mock()
            await bot.process_commands(make_msg(content))
            await asyncio.sleep(0)
            assert mock_reply.await_args.args[0] == GENERIC_ERROR
            assert mock_reply.await_args.kwargs["mention_author"] is False
            assert isinstance(mock_reply.await_args.kwargs["allowed_mentions"], discord.AllowedMentions)

    # Also verify global bot.db is None check replies GENERIC_ERROR before cog auth runs
    bot.db = None
    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch.object(commands.Context, "reply", new=AsyncMock()) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> timeout list"))
        await asyncio.sleep(0)
        assert mock_reply.await_args.args[0] == GENERIC_ERROR


async def test_cancel_timeout_success_not_timed_out_self_cancel_and_departed_user_id():
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    target = _make_member(user_id=TARGET_ID, roles=[100])
    cog, ctx = _make_context(author=caller, members=[caller, target])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    removed_timeout = UserTimeout(
        server_id="111000000000000001",
        user_id=str(TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.cancel_user_timeout", new=AsyncMock(return_value=removed_timeout)) as mock_cancel,
    ):
        await cog.cancel_timeout.callback(cog, ctx, target=f"<@{TARGET_ID}>")
        assert ctx.reply.await_args.args[0] == f"<@{TARGET_ID}>'s timeout has been canceled."
        mock_cancel.assert_awaited_once_with(db=ctx.bot.db, server_id="111000000000000001", user_id=str(TARGET_ID))

        # Raw snowflake ID for a departed user still cancels cleanly
        ctx.reply.reset_mock()
        mock_cancel.reset_mock()
        await cog.cancel_timeout.callback(cog, ctx, target=str(DEPARTED_ID))
        mock_cancel.assert_awaited_once_with(db=ctx.bot.db, server_id="111000000000000001", user_id=str(DEPARTED_ID))
        assert ctx.reply.await_args.args[0] == f"<@{DEPARTED_ID}>'s timeout has been canceled."

        # Self-cancel is explicitly blocked
        ctx.reply.reset_mock()
        mock_cancel.reset_mock()
        await cog.cancel_timeout.callback(cog, ctx, target=f"<@{ADMIN_ID}>")
        assert ctx.reply.await_args.args[0] == "You cannot cancel your own timeout."
        mock_cancel.assert_not_awaited()

        # Missing/extra/bad inputs
        for bad_target, expected in [
            (None, "specify the user"),
            (f"<@{TARGET_ID}> 15m", "Usage: `timeout cancel @user`"),
            (f"<@{TARGET_ID}", "Could not find that user"),
            (f"{TARGET_ID}>", "Could not find that user"),
            ("unknown_user", "Could not find that user"),
        ]:
            ctx.reply.reset_mock()
            await cog.cancel_timeout.callback(cog, ctx, target=bad_target)
            assert expected in ctx.reply.await_args.args[0]

        # Not currently timed out
        ctx.reply.reset_mock()
        mock_cancel.return_value = None
        await cog.cancel_timeout.callback(cog, ctx, target=f"<@{TARGET_ID}>")
        assert ctx.reply.await_args.args[0] == f"<@{TARGET_ID}> is not currently timed out."


async def test_list_timeouts_empty_populated_and_truncation():
    cog, ctx = _make_context()
    config = ServerConfig(server_id="111000000000000001", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(return_value=[])),
    ):
        await cog.list_timeouts.callback(cog, ctx)

    empty_embed = ctx.reply.await_args.kwargs["embed"]
    assert empty_embed.title == "Active Timeouts"
    assert empty_embed.description == "No users are currently timed out."
    assert empty_embed.color.value == EmbedColor.GOLD.hex_value

    t1 = UserTimeout(
        server_id="111000000000000001",
        user_id=str(TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC),
    )
    t2 = UserTimeout(
        server_id="111000000000000001",
        user_id=str(BOT_TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC),
    )
    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(return_value=[t1, t2])),
    ):
        ctx.reply.reset_mock()
        await cog.list_timeouts.callback(cog, ctx)

    list_embed = ctx.reply.await_args.kwargs["embed"]
    assert "view" not in ctx.reply.await_args.kwargs
    assert list_embed.color.value == EmbedColor.GOLD.hex_value
    assert f"<@{TARGET_ID}> — until <t:{int(t1.expires_at.timestamp())}:F>" in list_embed.description
    assert f"<@{BOT_TARGET_ID}> — until <t:{int(t2.expires_at.timestamp())}:F>" in list_embed.description
    assert list_embed.footer.text == "2 active timeouts"

    # Exactly 10 active timeouts still renders without pagination controls
    ten_timeouts = [
        UserTimeout(
            server_id="111000000000000001",
            user_id=str(100000000000000000 + idx),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC) + timedelta(minutes=idx),
        )
        for idx in range(TIMEOUT_LIST_PAGE_SIZE)
    ]
    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(return_value=ten_timeouts)),
    ):
        ctx.reply.reset_mock()
        await cog.list_timeouts.callback(cog, ctx)

    ten_embed = ctx.reply.await_args.kwargs["embed"]
    assert "view" not in ctx.reply.await_args.kwargs
    assert ten_embed.footer.text == "10 active timeouts"

    # Reject stray extra arguments
    with patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)):
        ctx.reply.reset_mock()
        await cog.list_timeouts.callback(cog, ctx, extra="unexpected")
        assert ctx.reply.await_args.args[0] == "Usage: `timeout list`"

    # More than 10 timeouts attaches caller-only TimeoutListView pagination controls
    many_timeouts = [
        UserTimeout(
            server_id="111000000000000001",
            user_id=str(100000000000000000 + idx),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC) + timedelta(minutes=idx),
        )
        for idx in range(25)
    ]
    sent_message = MagicMock(spec=discord.Message)
    ctx.reply = AsyncMock(return_value=sent_message)
    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(return_value=many_timeouts)),
    ):
        await cog.list_timeouts.callback(cog, ctx)

    page1_embed = ctx.reply.await_args.kwargs["embed"]
    page_view = ctx.reply.await_args.kwargs["view"]
    assert isinstance(page_view, TimeoutListView)
    assert page_view.message is sent_message
    assert page_view.author_id == ADMIN_ID
    assert page_view.page == 0
    assert page_view.total_pages == 3
    assert page_view.prev_button.disabled is True
    assert page_view.next_button.disabled is False
    assert len(page1_embed.description.splitlines()) == 10
    assert "**1.** <@100000000000000000>" in page1_embed.description
    assert "**10.** <@100000000000000009>" in page1_embed.description
    assert "**11.**" not in page1_embed.description
    assert page1_embed.footer.text == "Page 1 of 3 • 25 active timeouts"


async def test_timeout_list_view_pagination_caller_only_and_timeout():
    timeouts = [
        UserTimeout(
            server_id="111000000000000001",
            user_id=str(100000000000000000 + idx),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC) + timedelta(minutes=idx),
        )
        for idx in range(25)
    ]
    guild = _make_guild()
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    other_admin = _make_member(user_id=TARGET_ID, roles=[999])
    config = ServerConfig(server_id="111000000000000001", embed_color=EmbedColor.BLURPLE, admin_role_ids=["999"])

    view = TimeoutListView(
        db=MagicMock(),
        author_id=caller.id,
        timeouts=timeouts,
        embed_color=config.embed_color.hex_value,
    )
    msg = MagicMock(spec=discord.Message)
    msg.edit = AsyncMock()
    view.message = msg

    def make_interaction(user: MagicMock) -> MagicMock:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user = user
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        return interaction

    # Non-caller admin is rejected ephemerally and page does not change
    other_interaction = make_interaction(other_admin)
    await view.next_button.callback(other_interaction)
    other_interaction.response.send_message.assert_awaited_once_with(CALLER_ONLY_CONTROL_ERROR, ephemeral=True)
    assert view.page == 0

    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("views.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        # Caller flips to page 2
        next_1 = make_interaction(caller)
        await view.next_button.callback(next_1)
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False
        edit_embed_2 = next_1.response.edit_message.await_args.kwargs["embed"]
        assert "**11.** <@100000000000000010>" in edit_embed_2.description
        assert "**20.** <@100000000000000019>" in edit_embed_2.description
        assert edit_embed_2.footer.text == "Page 2 of 3 • 25 active timeouts"

        # Caller flips to page 3 (last page) -> Next disabled
        next_2 = make_interaction(caller)
        await view.next_button.callback(next_2)
        assert view.page == 2
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is True
        edit_embed_3 = next_2.response.edit_message.await_args.kwargs["embed"]
        assert len(edit_embed_3.description.splitlines()) == 5
        assert "**21.** <@100000000000000020>" in edit_embed_3.description
        assert "**25.** <@100000000000000024>" in edit_embed_3.description
        assert edit_embed_3.footer.text == "Page 3 of 3 • 25 active timeouts"

        # Caller flips back to page 2
        prev_1 = make_interaction(caller)
        await view.prev_button.callback(prev_1)
        assert view.page == 1
        assert view.prev_button.disabled is False
        assert view.next_button.disabled is False

    # View timeout disables both buttons and edits message
    await view.on_timeout()
    assert view.prev_button.disabled is True
    assert view.next_button.disabled is True
    msg.edit.assert_awaited_once_with(view=view)

    # Validation helper checks
    with pytest.raises(ValueError, match="page_size must be positive"):
        build_timeout_list_embed(timeouts=timeouts, embed_color=0x00FFFF, page_size=0)
    with pytest.raises(ValueError, match="page_size must be positive"):
        TimeoutListView(db=MagicMock(), author_id=caller.id, timeouts=timeouts, embed_color=0x00FFFF, page_size=0)


async def test_grouchibot_mention_dispatch_routes_timeout_subcommands_and_fallback():
    bot = GrouchiBot(connect_db=False)
    bot.db = MagicMock()
    await bot.add_cog(TimeoutCog(bot))
    assert [cmd.name for cmd in bot.commands] == ["timeout"]

    fake_bot_user = MagicMock(id=777777777777777777)
    fake_bot_user.display_name = "grouchibot"
    bot._connection.user = fake_bot_user

    admin = _make_member(user_id=ADMIN_ID, roles=[999])
    target = _make_member(user_id=TARGET_ID, roles=[100])
    guild = _make_guild(members=[admin, target])
    config = ServerConfig(server_id="111000000000000001", embed_color=DEFAULT_EMBED_COLOR, admin_role_ids=["999"])

    def make_msg(content: str) -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.content = content
        msg.author = admin
        msg.guild = guild
        msg.channel = MagicMock(spec=discord.TextChannel)
        msg.attachments = []
        msg.mentions = []
        msg.created_at = datetime.now(UTC)
        msg._state = bot._connection
        return msg

    saved = UserTimeout(
        server_id="111000000000000001",
        user_id=str(TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime.now(UTC) + timedelta(minutes=15),
    )

    with (
        patch("bot.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock(return_value=saved)) as mock_set,
        patch("cogs.timeout.cancel_user_timeout", new=AsyncMock(return_value=saved)) as mock_cancel,
        patch("cogs.timeout.list_active_timeouts", new=AsyncMock(return_value=[saved])) as mock_list,
        patch.object(
            commands.Context, "reply", new=AsyncMock(return_value=MagicMock(spec=discord.Message))
        ) as mock_reply,
    ):
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> timeout <@{TARGET_ID}> 15mins"))
        mock_set.assert_awaited_once()
        assert f"<@{TARGET_ID}> has been timed out until" in mock_reply.await_args.args[0]

        mock_reply.reset_mock()
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> timeout list"))
        mock_list.assert_awaited_once()
        assert mock_reply.await_args.kwargs["embed"].title == "Active Timeouts"

        mock_reply.reset_mock()
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> timeout cancel <@{TARGET_ID}>"))
        mock_cancel.assert_awaited_once()
        assert mock_reply.await_args.args[0] == f"<@{TARGET_ID}>'s timeout has been canceled."

        mock_reply.reset_mock()
        await bot.process_commands(make_msg(f"<@{fake_bot_user.id}> timeout lsit"))
        assert "Unknown timeout subcommand or member `lsit`" in mock_reply.await_args.args[0]
        guild.query_members.assert_not_awaited()


def test_get_expires_at_zeroes_microseconds_and_normalizes_utc():
    naive_now = datetime(2026, 11, 30, 12, 0, 5, 987654)
    assert get_expires_at(duration=timedelta(minutes=1), now=naive_now) == datetime(
        2026, 11, 30, 12, 1, 5, 0, tzinfo=UTC
    )

    offset_tz = timezone(timedelta(hours=-8))
    aware_now = datetime(2026, 11, 30, 12, 0, 5, 500000, tzinfo=offset_tz)
    assert get_expires_at(duration=timedelta(hours=1), now=aware_now) == datetime(2026, 11, 30, 21, 0, 5, 0, tzinfo=UTC)


async def test_timeout_user_supports_quoted_display_name_uncached_id_and_overwrite():
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    spaced_member = _make_member(user_id=TARGET_ID, roles=[100], display_name="Jake Smith")
    fetched_member = _make_member(user_id=DEPARTED_ID, roles=[100], display_name="Uncached Member")
    cog, ctx = _make_context(author=caller, members=[caller, spaced_member])
    ctx.guild.fetch_member = AsyncMock(return_value=fetched_member)
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])

    async def fake_set_user_timeout(*, db, server_id, user_id, moderator_id, expires_at):
        return UserTimeout(
            server_id=server_id,
            user_id=user_id,
            moderator_id=moderator_id,
            expires_at=expires_at,
        )

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.set_user_timeout", new=AsyncMock(side_effect=fake_set_user_timeout)) as mock_set,
    ):
        await cog.timeout_group.callback(cog, ctx, args='"Jake Smith" 1h 30m')
        first_kwargs = mock_set.await_args.kwargs
        assert first_kwargs["user_id"] == str(TARGET_ID)
        first_delta = first_kwargs["expires_at"] - datetime.now(UTC)
        assert timedelta(minutes=89) <= first_delta <= timedelta(minutes=91)

        # Overwrite active timeout with a longer duration
        ctx.reply.reset_mock()
        await cog.timeout_group.callback(cog, ctx, args='"Jake Smith" 2 hours')
        second_kwargs = mock_set.await_args.kwargs
        assert second_kwargs["user_id"] == str(TARGET_ID)
        second_delta = second_kwargs["expires_at"] - datetime.now(UTC)
        assert timedelta(hours=2) - timedelta(seconds=5) <= second_delta <= timedelta(hours=2) + timedelta(seconds=5)
        expected_epoch = int(second_kwargs["expires_at"].timestamp())
        assert ctx.reply.await_args.args[0] == f"<@{TARGET_ID}> has been timed out until <t:{expected_epoch}:F>."

        # Uncached raw ID resolves via REST guild.fetch_member
        ctx.reply.reset_mock()
        await cog.timeout_group.callback(cog, ctx, args=f"{DEPARTED_ID} 15mins")
        ctx.guild.fetch_member.assert_awaited_once_with(DEPARTED_ID)
        assert mock_set.await_args.kwargs["user_id"] == str(DEPARTED_ID)
        assert f"<@{DEPARTED_ID}> has been timed out until" in ctx.reply.await_args.args[0]


async def test_cancel_timeout_supports_quoted_display_name_and_rejects_unclosed_quote():
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    spaced_member = _make_member(user_id=TARGET_ID, roles=[100], display_name="Jake Smith")
    cog, ctx = _make_context(author=caller, members=[caller, spaced_member])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])
    removed_timeout = UserTimeout(
        server_id="111000000000000001",
        user_id=str(TARGET_ID),
        moderator_id=str(ADMIN_ID),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )

    with (
        patch("cogs.timeout.get_server_config", new=AsyncMock(return_value=config)),
        patch("cogs.timeout.cancel_user_timeout", new=AsyncMock(return_value=removed_timeout)) as mock_cancel,
    ):
        await cog.cancel_timeout.callback(cog, ctx, target='"Jake Smith"')
        mock_cancel.assert_awaited_once_with(
            db=ctx.bot.db,
            server_id="111000000000000001",
            user_id=str(TARGET_ID),
        )
        assert ctx.reply.await_args.args[0] == f"<@{TARGET_ID}>'s timeout has been canceled."

        ctx.reply.reset_mock()
        mock_cancel.reset_mock()
        await cog.cancel_timeout.callback(cog, ctx, target='"unclosed quote')
        assert "Invalid quote formatting" in ctx.reply.await_args.args[0]
        mock_cancel.assert_not_awaited()


async def test_timeout_list_embed_and_view_edge_cases():
    single_timeout = [
        UserTimeout(
            server_id="111000000000000001",
            user_id=str(TARGET_ID),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC),
        )
    ]
    single_embed = build_timeout_list_embed(timeouts=single_timeout, embed_color=0x00FFFF)
    assert single_embed.footer.text == "1 active timeout"

    many_timeouts = [
        UserTimeout(
            server_id="111000000000000001",
            user_id=str(100000000000000000 + idx),
            moderator_id=str(ADMIN_ID),
            expires_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC) + timedelta(minutes=idx),
        )
        for idx in range(25)
    ]
    assert "Page 1 of 3" in build_timeout_list_embed(timeouts=many_timeouts, embed_color=0x00FFFF, page=-5).footer.text
    assert "Page 3 of 3" in build_timeout_list_embed(timeouts=many_timeouts, embed_color=0x00FFFF, page=99).footer.text

    guild = _make_guild()
    caller = _make_member(user_id=ADMIN_ID, roles=[999])
    demoted_caller = _make_member(user_id=ADMIN_ID, roles=[100])
    config = ServerConfig(server_id="111000000000000001", admin_role_ids=["999"])
    view = TimeoutListView(db=MagicMock(), author_id=caller.id, timeouts=many_timeouts, embed_color=0x00FFFF)

    def make_interaction(user: MagicMock) -> MagicMock:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.guild = guild
        interaction.user = user
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        return interaction

    # Caller who lost admin role mid-session is rejected ephemerally
    demoted_interaction = make_interaction(demoted_caller)
    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("views.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        await view.next_button.callback(demoted_interaction)
    demoted_interaction.response.send_message.assert_awaited_once_with(ADMIN_PERMISSION_ERROR, ephemeral=True)
    assert view.page == 0

    # Boundary no-op click defers cleanly without editing
    boundary_interaction = make_interaction(caller)
    with (
        patch("views.common.fetch_active_timeout", new=AsyncMock(return_value=None)),
        patch("views.common.get_server_config", new=AsyncMock(return_value=config)),
    ):
        await view.prev_button.callback(boundary_interaction)
    boundary_interaction.response.defer.assert_awaited_once()
    boundary_interaction.response.edit_message.assert_not_awaited()

    # on_timeout handles missing message and Discord edit errors without raising
    view.message = None
    await view.on_timeout()

    view.message = MagicMock(spec=discord.Message)
    view.message.id = 123
    view.message.edit = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message"))
    await view.on_timeout()
    view.message.edit.assert_awaited_once_with(view=view)
