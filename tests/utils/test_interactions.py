import logging
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from utils.interactions import (
    SLASH_DEFER_POLICY_EXTRA_KEY,
    DeferredNoticeMode,
    SlashDeferPolicy,
    delete_deferred_public_placeholder,
    edit_ephemeral_deferred_error,
    edit_original_view,
    ensure_interaction_deferred,
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_deferred_error,
    send_ephemeral_followup_error,
    send_ephemeral_followup_notice,
    send_ephemeral_notice,
    send_followup_view,
    send_non_pinging_reply,
    set_interaction_deferred_mode,
    slash_defer_extras,
)


def _make_context() -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.channel = MagicMock(id=555)
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


def _make_interaction(*, done: bool = False, guild_id: int | None = 111) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = MagicMock(id=guild_id) if guild_id is not None else None
    interaction.guild_id = guild_id
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = done
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.delete_original_response = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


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
    args, kwargs = context.reply.await_args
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

    args, kwargs = context.reply.await_args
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

    with caplog.at_level(logging.WARNING):
        result = await send_non_pinging_reply(context=context, message="hello")

    assert result is None
    assert "Failed to send reply in channel 555" in caplog.text


async def test_send_ephemeral_notice_paths_and_http_error_handling(caplog: pytest.LogCaptureFixture):
    initial = _make_interaction(done=False)
    await send_ephemeral_notice(interaction=initial, message="first")
    initial.response.send_message.assert_awaited_once_with("first", ephemeral=True)
    initial.followup.send.assert_not_awaited()

    followup = _make_interaction(done=True)
    await send_ephemeral_notice(interaction=followup, message="second")
    followup.followup.send.assert_awaited_once_with("second", ephemeral=True)
    followup.response.send_message.assert_not_awaited()

    failing = _make_interaction(done=False, guild_id=None)
    failing.guild_id = 999
    failing.response.send_message = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await send_ephemeral_notice(interaction=failing, message="ignored")
    assert "Failed to send ephemeral notice in server 999" in caplog.text


async def test_send_ephemeral_followup_error_handles_delete_success_not_found_and_http_error(
    caplog: pytest.LogCaptureFixture,
):
    normal = _make_interaction()
    await send_ephemeral_followup_error(interaction=normal, message="error text")
    normal.delete_original_response.assert_awaited_once_with()
    normal.followup.send.assert_awaited_once_with("error text", ephemeral=True)

    missing = _make_interaction()
    missing.delete_original_response = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"})
    )
    await send_ephemeral_followup_error(interaction=missing, message="still sent")
    missing.followup.send.assert_awaited_once_with("still sent", ephemeral=True)

    failed_delete = _make_interaction()
    failed_delete.delete_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await send_ephemeral_followup_error(interaction=failed_delete, message="kept private")
    failed_delete.followup.send.assert_not_awaited()
    assert "Failed to delete deferred response (status=500)" in caplog.text


async def test_delete_deferred_public_placeholder_handles_success_not_found_and_http_error(
    caplog: pytest.LogCaptureFixture,
):
    custom_log = logging.getLogger("tests.utils.test_interactions.custom")

    ok_ix = _make_interaction()
    assert await delete_deferred_public_placeholder(interaction=ok_ix, log=custom_log) is True
    ok_ix.delete_original_response.assert_awaited_once_with()

    missing_ix = _make_interaction()
    missing_ix.delete_original_response = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 0, "message": "Unknown"})
    )
    assert await delete_deferred_public_placeholder(interaction=missing_ix, log=custom_log) is True

    err_ix = _make_interaction()
    err_ix.delete_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING, logger="tests.utils.test_interactions.custom"):
        assert await delete_deferred_public_placeholder(interaction=err_ix, log=custom_log) is False
    assert "Failed to delete deferred response (status=500)" in caplog.text


async def test_send_ephemeral_followup_notice_deletes_and_ignores_followup_http_error(
    caplog: pytest.LogCaptureFixture,
):
    ok = _make_interaction()
    await send_ephemeral_followup_notice(interaction=ok, message="private notice")
    ok.delete_original_response.assert_awaited_once_with()
    ok.followup.send.assert_awaited_once_with("private notice", ephemeral=True)

    failing = _make_interaction(guild_id=None)
    failing.guild_id = 888
    failing.followup.send = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await send_ephemeral_followup_notice(interaction=failing, message="ignored")
    failing.delete_original_response.assert_awaited_once_with()
    assert "Failed to send ephemeral followup notice in server 888" in caplog.text


async def test_edit_ephemeral_deferred_error_handles_success_and_http_exception(caplog: pytest.LogCaptureFixture):
    normal = _make_interaction()
    await edit_ephemeral_deferred_error(interaction=normal, message="bad input")
    normal.edit_original_response.assert_awaited_once()
    kwargs = normal.edit_original_response.await_args.kwargs
    assert kwargs["content"] == "bad input"
    _assert_no_mentions(kwargs["allowed_mentions"])

    failing = _make_interaction(guild_id=None)
    failing.guild_id = 777
    failing.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await edit_ephemeral_deferred_error(interaction=failing, message="ignored")
    assert "Failed to edit deferred ephemeral response with error in server 777" in caplog.text


async def test_send_deferred_error_routes_and_ignores_http_exception(caplog: pytest.LogCaptureFixture):
    eph_ix = _make_interaction()
    await send_deferred_error(interaction=eph_ix, message="private error", is_ephemeral=True)
    eph_ix.edit_original_response.assert_awaited_once()
    eph_kwargs = eph_ix.edit_original_response.await_args.kwargs
    assert eph_kwargs["content"] == "private error"
    _assert_no_mentions(eph_kwargs["allowed_mentions"])
    eph_ix.delete_original_response.assert_not_awaited()
    eph_ix.followup.send.assert_not_awaited()

    eph_fail = _make_interaction(guild_id=None)
    eph_fail.guild_id = 777
    eph_fail.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await send_deferred_error(interaction=eph_fail, message="ignored", is_ephemeral=True)
    assert "Failed to edit deferred ephemeral response with error in server 777" in caplog.text

    pub_ix = _make_interaction()
    await send_deferred_error(interaction=pub_ix, message="public-mode error", is_ephemeral=False)
    pub_ix.delete_original_response.assert_awaited_once_with()
    pub_ix.followup.send.assert_awaited_once_with("public-mode error", ephemeral=True)
    pub_ix.edit_original_response.assert_not_awaited()

    pub_fail = _make_interaction(guild_id=None)
    pub_fail.guild_id = 888
    pub_fail.followup.send = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    with caplog.at_level(logging.WARNING):
        await send_deferred_error(interaction=pub_fail, message="ignored", is_ephemeral=False)
    pub_fail.delete_original_response.assert_awaited_once_with()
    assert "Failed to send ephemeral followup notice in server 888" in caplog.text


async def test_edit_original_view_and_send_followup_view_stop_view_on_error():
    ok_ix = _make_interaction()
    ok_view = MagicMock(spec=discord.ui.LayoutView)
    await edit_original_view(interaction=ok_ix, view=ok_view)
    ok_ix.edit_original_response.assert_awaited_once()
    assert ok_ix.edit_original_response.await_args.kwargs["view"] is ok_view
    _assert_no_mentions(ok_ix.edit_original_response.await_args.kwargs["allowed_mentions"])
    ok_view.stop.assert_not_called()

    explicit_ix = _make_interaction()
    explicit_view = MagicMock(spec=discord.ui.LayoutView)
    explicit_mentions = discord.AllowedMentions(
        users=[discord.Object(id=123), discord.Object(id=456)],
        roles=False,
        everyone=False,
        replied_user=False,
    )
    await edit_original_view(
        interaction=explicit_ix,
        view=explicit_view,
        allowed_mentions=explicit_mentions,
    )
    explicit_ix.edit_original_response.assert_awaited_once()
    assert explicit_ix.edit_original_response.await_args.kwargs["view"] is explicit_view
    assert explicit_ix.edit_original_response.await_args.kwargs["allowed_mentions"] is explicit_mentions
    explicit_view.stop.assert_not_called()

    fail_ix = _make_interaction()
    fail_ix.edit_original_response = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    fail_view = MagicMock(spec=discord.ui.LayoutView)
    with pytest.raises(discord.HTTPException):
        await edit_original_view(interaction=fail_ix, view=fail_view, allowed_mentions=explicit_mentions)
    fail_view.stop.assert_called_once_with()

    sent_msg = MagicMock(spec=discord.Message)
    pub_ix = _make_interaction()
    pub_ix.followup.send = AsyncMock(return_value=sent_msg)
    pub_view = MagicMock(spec=discord.ui.LayoutView)
    returned = await send_followup_view(interaction=pub_ix, view=pub_view)
    assert returned is sent_msg
    assert pub_ix.followup.send.await_args is not None
    pub_kwargs = pub_ix.followup.send.await_args.kwargs
    assert pub_kwargs["view"] is pub_view
    assert pub_kwargs["wait"] is True
    _assert_no_mentions(pub_kwargs["allowed_mentions"])
    pub_view.stop.assert_not_called()

    pub_fail_ix = _make_interaction()
    pub_fail_ix.followup.send = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=500, reason="Error"), {"code": 0, "message": "Err"})
    )
    pub_fail_view = MagicMock(spec=discord.ui.LayoutView)
    with pytest.raises(discord.HTTPException):
        await send_followup_view(interaction=pub_fail_ix, view=pub_fail_view)
    pub_fail_view.stop.assert_called_once_with()


async def test_slash_defer_extras_deferred_mode_tracking_and_ensure_interaction_deferred():
    assert {policy.name for policy in SlashDeferPolicy} == {
        "PUBLIC",
        "EPHEMERAL",
        "NONE",
        "EPHEMERAL_UNLESS_PUBLIC",
        "PUBLIC_IF_USER",
        "EPHEMERAL_IF_USER",
        "PUBLIC_IN_BOUND_ROTATION",
        "PUBLIC_IN_RUNNING_ROTATION",
    }
    assert slash_defer_extras(SlashDeferPolicy.PUBLIC) == {
        SLASH_DEFER_POLICY_EXTRA_KEY: SlashDeferPolicy.PUBLIC,
    }

    # MagicMock without stored mode defaults safely to NONE
    mock_ix = _make_interaction(done=False)
    assert get_interaction_deferred_mode(interaction=mock_ix) is DeferredNoticeMode.NONE

    # Stores in extras dict when present, or attribute otherwise
    mock_ix.extras = {}
    set_interaction_deferred_mode(interaction=mock_ix, mode=DeferredNoticeMode.EPHEMERAL_THINKING)
    assert get_interaction_deferred_mode(interaction=mock_ix) is DeferredNoticeMode.EPHEMERAL_THINKING

    # ensure_interaction_deferred defers once with no kwargs for ephemeral=None -> PUBLIC_THINKING
    pub_ix = _make_interaction(done=False)
    pub_ix.extras = {}
    pub_ix.response.defer = AsyncMock(
        side_effect=lambda **_k: pub_ix.response.is_done.configure_mock(return_value=True)
    )
    assert await ensure_interaction_deferred(interaction=pub_ix) is DeferredNoticeMode.PUBLIC_THINKING
    pub_ix.response.defer.assert_awaited_once_with()
    # Second call when already done is a no-op and returns stored mode
    assert await ensure_interaction_deferred(interaction=pub_ix) is DeferredNoticeMode.PUBLIC_THINKING
    pub_ix.response.defer.assert_awaited_once_with()

    # ephemeral=True -> EPHEMERAL_THINKING
    eph_ix = _make_interaction(done=False)
    eph_ix.extras = {}
    eph_ix.response.defer = AsyncMock()
    eph_mode = await ensure_interaction_deferred(interaction=eph_ix, ephemeral=True)
    assert eph_mode is DeferredNoticeMode.EPHEMERAL_THINKING
    eph_ix.response.defer.assert_awaited_once_with(ephemeral=True)

    # send_deferred_ephemeral_notice routes by DeferredNoticeMode
    none_ix = _make_interaction(done=False)
    await send_deferred_ephemeral_notice(interaction=none_ix, message="m1", deferred_mode=DeferredNoticeMode.NONE)
    none_ix.response.send_message.assert_awaited_once_with("m1", ephemeral=True)

    pub_notice_ix = _make_interaction(done=True)
    await send_deferred_ephemeral_notice(
        interaction=pub_notice_ix,
        message="m2",
        deferred_mode=DeferredNoticeMode.PUBLIC_THINKING,
    )
    pub_notice_ix.delete_original_response.assert_awaited_once_with()
    pub_notice_ix.followup.send.assert_awaited_once_with("m2", ephemeral=True)

    eph_notice_ix = _make_interaction(done=True)
    await send_deferred_ephemeral_notice(
        interaction=eph_notice_ix,
        message="m3",
        deferred_mode=DeferredNoticeMode.EPHEMERAL_THINKING,
    )
    eph_notice_ix.edit_original_response.assert_awaited_once()
    assert eph_notice_ix.edit_original_response.await_args.kwargs["content"] == "m3"
