from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from utils import send_ephemeral_notice as pkg_send_ephemeral_notice
from utils import send_non_pinging_reply as pkg_send_non_pinging_reply
from utils.interactions import send_ephemeral_notice, send_non_pinging_reply


def _make_context() -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.channel = MagicMock(id=555)
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


def _make_interaction(*, done: bool = False) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(id=111)
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = done
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def test_interactions_helpers_reexported_from_utils():
    assert pkg_send_non_pinging_reply is send_non_pinging_reply
    assert pkg_send_ephemeral_notice is send_ephemeral_notice


def _assert_no_mentions(allowed_mentions: object) -> None:
    assert isinstance(allowed_mentions, discord.AllowedMentions)
    assert allowed_mentions.everyone is False
    assert allowed_mentions.users is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.replied_user is False


async def test_send_non_pinging_reply_with_message_and_options():
    context = _make_context()
    embed = discord.Embed(title="Test")
    view = MagicMock(spec=discord.ui.LayoutView)
    file = MagicMock(spec=discord.File)

    msg = await send_non_pinging_reply(
        context=context,
        message="hello <@123>",
        embed=embed,
        view=view,
        file=file,
        delete_after=10.0,
    )

    assert msg is context.reply.return_value
    context.reply.assert_awaited_once()
    args, kwargs = context.reply.call_args
    assert args == ("hello <@123>",)
    assert kwargs["mention_author"] is False
    _assert_no_mentions(kwargs["allowed_mentions"])
    assert kwargs["embed"] is embed
    assert kwargs["view"] is view
    assert kwargs["file"] is file
    assert kwargs["delete_after"] == 10.0


async def test_send_non_pinging_reply_without_message_supports_files_sequence():
    context = _make_context()
    view = MagicMock(spec=discord.ui.LayoutView)
    files = [MagicMock(spec=discord.File)]

    await send_non_pinging_reply(context=context, view=view, files=files)

    args, kwargs = context.reply.call_args
    assert args == ()
    assert kwargs["mention_author"] is False
    _assert_no_mentions(kwargs["allowed_mentions"])
    assert kwargs["view"] is view
    assert kwargs["files"] == files


async def test_send_non_pinging_reply_rejects_both_file_and_files():
    context = _make_context()
    with pytest.raises(ValueError, match="Cannot pass both file and files"):
        await send_non_pinging_reply(
            context=context,
            file=MagicMock(spec=discord.File),
            files=[MagicMock(spec=discord.File)],
        )
    context.reply.assert_not_awaited()


async def test_send_non_pinging_reply_logs_and_returns_none_on_http_exception(caplog: pytest.LogCaptureFixture):
    context = _make_context()
    context.reply = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )

    with caplog.at_level("WARNING"):
        result = await send_non_pinging_reply(context=context, message="hello")

    assert result is None
    assert "Failed to send reply in channel 555" in caplog.text


async def test_send_ephemeral_notice_paths_and_http_error_handling():
    initial = _make_interaction(done=False)
    await send_ephemeral_notice(interaction=initial, message="first")
    initial.response.send_message.assert_awaited_once_with("first", ephemeral=True)
    initial.followup.send.assert_not_awaited()

    followup = _make_interaction(done=True)
    await send_ephemeral_notice(interaction=followup, message="second")
    followup.followup.send.assert_awaited_once_with("second", ephemeral=True)
    followup.response.send_message.assert_not_awaited()

    failing = _make_interaction(done=False)
    failing.response.send_message = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    await send_ephemeral_notice(interaction=failing, message="ignored")
