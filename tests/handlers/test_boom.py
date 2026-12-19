import io
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.boom import handle_boom
from handlers.common import get_command_metric_outcome, is_mention_command_succeeded
from utils.constants import GUILD_ONLY_ERROR
from views.boom import BOOM_IMAGE_FILENAME, BOOM_RENDER_ERROR


def _make_context(*, guild_id: int | None = 111) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    if guild_id is None:
        context.guild = None
    else:
        context.guild = MagicMock(spec=discord.Guild)
        context.guild.id = guild_id
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.channel = MagicMock(spec=discord.TextChannel)
    context.channel.id = 333
    context.message = MagicMock(spec=discord.Message)
    context.message.mentions = []
    return context


async def test_handle_boom_rejects_dm_context():
    context = _make_context(guild_id=None)

    with (
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock()) as mock_build,
        patch("handlers.common.send_non_pinging_reply", new=AsyncMock()) as mock_reply,
    ):
        await handle_boom(context=context, args="<@444>")

    mock_build.assert_not_awaited()
    mock_reply.assert_awaited_once_with(context=context, message=GUILD_ONLY_ERROR)
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert not is_mention_command_succeeded(context=context)


@pytest.mark.parametrize(
    ("args", "expected_message"),
    [
        (None, "Please mention a user to boom (Usage: `boom @user`)."),
        ("   ", "Please mention a user to boom (Usage: `boom @user`)."),
        ("not-a-mention", "Please mention a user to boom (Usage: `boom @user`)."),
        ("<@&123456789012345678>", "You cannot boom a role! Please mention a user instead."),
        ("@everyone", "You cannot boom `@everyone` or `@here`! Please mention a user instead."),
        (
            "<@123456789012345678> <@234567890123456789>",
            "Please mention only one user to boom (Usage: `boom @user`).",
        ),
        ("<@123456789012345678> extra", "Usage: `boom @user`"),
    ],
)
async def test_handle_boom_rejects_invalid_target_args(args: str | None, expected_message: str):
    context = _make_context()

    with (
        patch("handlers.boom.resolve_guild_member_by_id", new=AsyncMock()) as mock_resolve,
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock()) as mock_build,
        patch("handlers.boom.send_non_pinging_reply", new=AsyncMock()) as mock_reply,
    ):
        await handle_boom(context=context, args=args)

    mock_resolve.assert_not_awaited()
    mock_build.assert_not_awaited()
    mock_reply.assert_awaited_once_with(context=context, message=expected_message)
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert not is_mention_command_succeeded(context=context)


async def test_handle_boom_rejects_unresolved_member():
    context = _make_context()

    with (
        patch("handlers.boom.resolve_guild_member_by_id", new=AsyncMock(return_value=None)),
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock()) as mock_build,
        patch("handlers.boom.send_non_pinging_reply", new=AsyncMock()) as mock_reply,
    ):
        await handle_boom(context=context, args="<@123456789012345678>")

    mock_build.assert_not_awaited()
    mock_reply.assert_awaited_once_with(
        context=context,
        message="Could not find server member <@123456789012345678>.",
    )
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert not is_mention_command_succeeded(context=context)


async def test_handle_boom_reports_render_error():
    context = _make_context()
    target = MagicMock(spec=discord.Member)
    target.id = 123456789012345678

    with (
        patch("handlers.boom.resolve_guild_member_by_id", new=AsyncMock(return_value=target)),
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock(return_value=None)),
        patch("handlers.boom.send_non_pinging_reply", new=AsyncMock()) as mock_reply,
    ):
        await handle_boom(context=context, args="<@123456789012345678>")

    mock_reply.assert_awaited_once_with(context=context, message=BOOM_RENDER_ERROR)
    assert get_command_metric_outcome(target=context) is MetricOutcome.ERROR
    assert not is_mention_command_succeeded(context=context)


@pytest.mark.parametrize(
    ("target_id", "is_bot"),
    [
        (123456789012345678, False),  # regular member
        (222222222222222222, False),  # self-target
        (333333333333333333, True),  # bot target
    ],
)
async def test_handle_boom_sends_file_and_marks_succeeded(target_id: int, is_bot: bool):
    context = _make_context()
    context.author.id = 222222222222222222
    target = MagicMock(spec=discord.Member)
    target.id = target_id
    target.bot = is_bot
    boom_file = discord.File(io.BytesIO(b"png"), filename=BOOM_IMAGE_FILENAME)
    sent_message = MagicMock(spec=discord.Message)

    with (
        patch("handlers.boom.resolve_guild_member_by_id", new=AsyncMock(return_value=target)),
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock(return_value=boom_file)) as mock_build,
        patch("handlers.boom.send_non_pinging_reply", new=AsyncMock(return_value=sent_message)) as mock_reply,
    ):
        await handle_boom(context=context, args=f"<@{target_id}>")

    mock_build.assert_awaited_once_with(member=target)
    mock_reply.assert_awaited_once_with(context=context, file=boom_file)
    assert get_command_metric_outcome(target=context) is None
    assert is_mention_command_succeeded(context=context)


async def test_handle_boom_does_not_mark_succeeded_when_reply_fails():
    context = _make_context()
    target = MagicMock(spec=discord.Member)
    target.id = 123456789012345678
    boom_file = discord.File(io.BytesIO(b"png"), filename=BOOM_IMAGE_FILENAME)

    with (
        patch("handlers.boom.resolve_guild_member_by_id", new=AsyncMock(return_value=target)),
        patch("handlers.boom.build_boom_avatar_file", new=AsyncMock(return_value=boom_file)),
        patch("handlers.boom.send_non_pinging_reply", new=AsyncMock(return_value=None)),
    ):
        await handle_boom(context=context, args="<@123456789012345678>")

    assert get_command_metric_outcome(target=context) is MetricOutcome.ERROR
    assert not is_mention_command_succeeded(context=context)
