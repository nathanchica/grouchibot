from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from pymongo.errors import ServerSelectionTimeoutError

from db.constants import EmbedColor
from db.models import ServerConfig, UserTimeout
from handlers.common import is_mention_command_succeeded
from handlers.timeout import handle_cancel_timeout, handle_list_timeouts, handle_timeout
from services.context import GuildContext
from services.timeout.actions import ApplyTimeoutResult, CancelTimeoutResult
from services.timeout.errors import TimeoutServiceError
from utils.duration import DurationErrorCode
from views.timeout.formatting import TIMEOUT_LIST_PAGE_SIZE, format_timeout_error_message
from views.timeout.list_view import TimeoutListView


def _make_bot() -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.db = MagicMock()
    bot.user = MagicMock(spec=discord.ClientUser)
    bot.user.display_name = "grouchibot"
    return bot


def _make_context(*, reply_message: MagicMock | None = None) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.guild = MagicMock(spec=discord.Guild)
    context.guild.id = 111
    context.guild.me = MagicMock(spec=discord.Member)
    context.guild.me.display_name = "grouchibot"
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.reply = AsyncMock(return_value=reply_message or MagicMock(spec=discord.Message))
    return context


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


async def test_handle_timeout_returns_early_when_unauthorized():
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=None)) as mock_auth,
        patch("handlers.timeout.apply_mention_timeout", new=AsyncMock()) as mock_apply,
    ):
        await handle_timeout(bot=bot, context=context, args="@user 10m")

    mock_auth.assert_awaited_once_with(db=bot.db, context=context)
    mock_apply.assert_not_awaited()
    context.reply.assert_not_awaited()


@pytest.mark.parametrize("raw_args", [None, "", "   \n\t "])
async def test_handle_timeout_without_args_displays_usage_embed(raw_args: str | None):
    bot = _make_bot()
    context = _make_context()
    config = ServerConfig(server_id="111", embed_color=EmbedColor.BLURPLE, admin_role_ids=["999"])

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.apply_mention_timeout", new=AsyncMock()) as mock_apply,
    ):
        await handle_timeout(bot=bot, context=context, args=raw_args)

    mock_apply.assert_not_awaited()
    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "timeout"
    assert embed.color is not None and embed.color.value == EmbedColor.BLURPLE.hex_value
    field_names = [field.name for field in embed.fields]
    assert "@grouchibot timeout @user <time>" in field_names
    assert "@grouchibot timeout cancel @user" in field_names
    assert "@grouchibot timeout list" in field_names
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_timeout_success_formats_applied_message():
    bot = _make_bot()
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    expires_at = datetime(2026, 12, 4, 15, 30, 0, tzinfo=UTC)
    result = ApplyTimeoutResult(
        timeout=UserTimeout(
            server_id="111",
            user_id="333",
            moderator_id="222",
            expires_at=expires_at,
        )
    )

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.apply_mention_timeout", new=AsyncMock(return_value=result)) as mock_apply,
    ):
        await handle_timeout(bot=bot, context=context, args="<@333> 10m")

    mock_apply.assert_awaited_once_with(db=bot.db, context=context, args="<@333> 10m")
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (f"<@333> has been timed out until <t:{int(expires_at.timestamp())}:F>.",)
    assert is_mention_command_succeeded(context=context) is True


@pytest.mark.parametrize(
    "service_error",
    [
        TimeoutServiceError.invalid_quotes(),
        TimeoutServiceError.duration(code=DurationErrorCode.TOO_SHORT),
        TimeoutServiceError.member_not_found(token="lsit", has_duration=False),
        TimeoutServiceError.bot_target(),
        TimeoutServiceError.self_timeout(),
    ],
)
async def test_handle_timeout_formats_service_errors(service_error: TimeoutServiceError):
    bot = _make_bot()
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.apply_mention_timeout", new=AsyncMock(side_effect=service_error)),
    ):
        await handle_timeout(bot=bot, context=context, args="bad")

    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (format_timeout_error_message(error=service_error),)
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_timeout_propagates_unexpected_errors():
    bot = _make_bot()
    context = _make_context()
    config = ServerConfig(server_id="111", admin_role_ids=["999"])
    db_err = ServerSelectionTimeoutError("db down")

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.apply_mention_timeout", new=AsyncMock(side_effect=db_err)),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await handle_timeout(bot=bot, context=context, args="<@333> 10m")

    context.reply.assert_not_awaited()


async def test_handle_cancel_timeout_returns_early_when_unauthorized():
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.timeout.is_authorized_admin", new=AsyncMock(return_value=False)) as mock_auth,
        patch("handlers.timeout.cancel_mention_timeout", new=AsyncMock()) as mock_cancel,
    ):
        await handle_cancel_timeout(db=db, context=context, target="<@333>")

    mock_auth.assert_awaited_once_with(db=db, context=context)
    mock_cancel.assert_not_awaited()
    context.reply.assert_not_awaited()


@pytest.mark.parametrize(
    ("canceled", "expected_message"),
    [
        (True, "<@333>'s timeout has been canceled."),
        (False, "<@333> is not currently timed out."),
    ],
)
async def test_handle_cancel_timeout_success_and_not_active(canceled: bool, expected_message: str):
    db = MagicMock()
    context = _make_context()
    result = CancelTimeoutResult(user_id="333", canceled=canceled)

    with (
        patch("handlers.timeout.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.timeout.cancel_mention_timeout", new=AsyncMock(return_value=result)) as mock_cancel,
    ):
        await handle_cancel_timeout(db=db, context=context, target="<@333>")

    mock_cancel.assert_awaited_once_with(db=db, context=context, target="<@333>")
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (expected_message,)
    assert is_mention_command_succeeded(context=context) is True

    # A canceled timeout marks succeeded even if Discord reply delivery fails, whereas a non-active reply does not.
    canceled_reply_fail_ctx = _make_context()
    with (
        patch("handlers.timeout.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.timeout.cancel_mention_timeout", new=AsyncMock(return_value=result)),
        patch("handlers.timeout.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_cancel_timeout(db=db, context=canceled_reply_fail_ctx, target="<@333>")
    assert is_mention_command_succeeded(context=canceled_reply_fail_ctx) is canceled


@pytest.mark.parametrize(
    "service_error",
    [
        TimeoutServiceError.missing_cancel_target(),
        TimeoutServiceError.user_not_found(),
        TimeoutServiceError.self_cancel(),
        TimeoutServiceError.invalid_usage(subcommand="cancel"),
    ],
)
async def test_handle_cancel_timeout_formats_service_errors(service_error: TimeoutServiceError):
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.timeout.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.timeout.cancel_mention_timeout", new=AsyncMock(side_effect=service_error)),
    ):
        await handle_cancel_timeout(db=db, context=context, target=None)

    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == (format_timeout_error_message(error=service_error),)
    assert is_mention_command_succeeded(context=context) is False


async def test_handle_cancel_timeout_propagates_unexpected_errors():
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.timeout.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch(
            "handlers.timeout.cancel_mention_timeout", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))
        ),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await handle_cancel_timeout(db=db, context=context, target="<@333>")

    context.reply.assert_not_awaited()


async def test_handle_list_timeouts_returns_early_when_unauthorized():
    db = MagicMock()
    context = _make_context()

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=None)) as mock_auth,
        patch("handlers.timeout.list_server_timeouts", new=AsyncMock()) as mock_list,
    ):
        await handle_list_timeouts(db=db, context=context)

    mock_auth.assert_awaited_once_with(db=db, context=context)
    mock_list.assert_not_awaited()
    context.reply.assert_not_awaited()


async def test_handle_list_timeouts_formats_service_error_and_propagates_unexpected():
    db = MagicMock()
    context = _make_context()
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch(
            "handlers.timeout.list_server_timeouts",
            new=AsyncMock(side_effect=TimeoutServiceError.invalid_usage(subcommand="list")),
        ) as mock_list,
    ):
        await handle_list_timeouts(db=db, context=context, extra="unexpected")

    mock_list.assert_awaited_once_with(
        ctx=GuildContext.from_command(context=context, db=db),
        extra="unexpected",
    )
    args, _kwargs = _assert_non_pinging_reply(context)
    assert args == ("Usage: `timeout list`",)

    err_context = _make_context()
    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.list_server_timeouts", new=AsyncMock(side_effect=ServerSelectionTimeoutError("down"))),
        pytest.raises(ServerSelectionTimeoutError),
    ):
        await handle_list_timeouts(db=db, context=err_context)

    err_context.reply.assert_not_awaited()


@pytest.mark.parametrize("count", [0, TIMEOUT_LIST_PAGE_SIZE])
async def test_handle_list_timeouts_single_page_replies_with_embed_only(count: int):
    db = MagicMock()
    context = _make_context()
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GOLD, admin_role_ids=["999"])
    base_expiry = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    timeouts = [
        UserTimeout(
            server_id="111",
            user_id=str(1000 + idx),
            moderator_id="222",
            expires_at=base_expiry + timedelta(minutes=idx),
        )
        for idx in range(count)
    ]

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.list_server_timeouts", new=AsyncMock(return_value=timeouts)),
    ):
        await handle_list_timeouts(db=db, context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    assert "view" not in kwargs
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.title == "Active Timeouts"
    assert embed.color is not None and embed.color.value == EmbedColor.GOLD.hex_value
    if count == 0:
        assert embed.description == "No users are currently timed out."
    else:
        assert embed.footer.text == f"{count} active timeouts"


async def test_handle_list_timeouts_multipage_replies_with_view_and_binds_message():
    db = MagicMock()
    sent_message = MagicMock(spec=discord.Message)
    context = _make_context(reply_message=sent_message)
    config = ServerConfig(server_id="111", embed_color=EmbedColor.GREEN, admin_role_ids=["999"])
    base_expiry = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
    timeouts = [
        UserTimeout(
            server_id="111",
            user_id=str(1000 + idx),
            moderator_id="222",
            expires_at=base_expiry + timedelta(minutes=idx),
        )
        for idx in range(TIMEOUT_LIST_PAGE_SIZE + 2)
    ]

    with (
        patch("handlers.timeout.authorize_guild_admin_config", new=AsyncMock(return_value=config)),
        patch("handlers.timeout.list_server_timeouts", new=AsyncMock(return_value=timeouts)),
    ):
        await handle_list_timeouts(db=db, context=context)

    args, kwargs = _assert_non_pinging_reply(context)
    assert args == ()
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.color is not None and embed.color.value == EmbedColor.GREEN.hex_value
    assert embed.footer.text == f"Page 1 of 2 • {TIMEOUT_LIST_PAGE_SIZE + 2} active timeouts"

    view = kwargs["view"]
    assert isinstance(view, TimeoutListView)
    assert view.db is db
    assert view.author_id == context.author.id
    assert view.timeouts == tuple(timeouts)
    assert view.embed_color == EmbedColor.GREEN.hex_value
    assert view.message is sent_message
    assert is_mention_command_succeeded(context=context) is True
