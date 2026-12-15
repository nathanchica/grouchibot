from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from command_docs.availability import AVAILABILITY_COMMAND_DOCS
from data.metrics.constants import MetricOutcome
from data.server_config.constants import EmbedColor
from handlers.availability.mention import handle_mention_availability
from handlers.common import get_command_metric_outcome, get_mention_metric_command, is_mention_command_succeeded
from services.availability.errors import AvailabilityError
from services.availability.mention_parser import (
    AvailabilityMentionAction,
    AvailabilityMentionParseResult,
    ParsedAvailabilityMentionCommand,
)
from services.availability.types import EffectiveAvailabilityView, ProjectedDisplayDay, ProjectedDisplayWindow
from utils.constants import GUILD_ONLY_ERROR
from utils.timezone import get_timezone_info
from views.availability.availability_view import AvailabilityView
from views.availability.formatting import (
    format_availability_error_message,
    format_mention_availability_redirect_message,
)


def _make_member(*, user_id: int = 222, name: str = "Alice") -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = name
    member.display_avatar = MagicMock()
    member.display_avatar.url = f"https://cdn.example/{user_id}.png"
    member.bot = False
    member.system = False
    return member


def _make_context(*, guild_id: int | None = 111, actor_id: int = 222) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = _make_member(user_id=actor_id)
    if guild_id is None:
        context.guild = None
    else:
        context.guild = MagicMock(spec=discord.Guild)
        context.guild.id = guild_id
    context.channel = MagicMock(spec=discord.TextChannel)
    context.channel.id = 999
    context.message = MagicMock(spec=discord.Message)
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


def _assert_non_pinging_reply(mock_call: AsyncMock) -> dict[str, object]:
    kwargs = mock_call.await_args.kwargs
    assert kwargs["mention_author"] is False
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return kwargs


async def test_handle_mention_availability_rejects_dm_and_parse_errors() -> None:
    bot = _make_bot()
    dm_context = _make_context(guild_id=None)
    await handle_mention_availability(bot=bot, context=dm_context, args=None)
    assert dm_context.reply.await_args.args == (GUILD_ONLY_ERROR,)
    assert get_command_metric_outcome(target=dm_context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=dm_context) is False

    context = _make_context()
    parse_err = AvailabilityMentionParseResult(
        error=AvailabilityError.member_not_found(user_id=333),
        action="view",
    )
    with patch(
        "handlers.availability.mention.parse_availability_mention_args",
        new=AsyncMock(return_value=parse_err),
    ):
        await handle_mention_availability(bot=bot, context=context, args="<@333>")

    assert get_mention_metric_command(context=context) == "availability.view"
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=context) is False
    assert context.reply.await_args.args == (format_availability_error_message(error=parse_err.error),)


async def test_handle_mention_availability_help_and_send_failure() -> None:
    bot = _make_bot()
    context = _make_context()
    parsed = AvailabilityMentionParseResult(
        command=ParsedAvailabilityMentionCommand(action="help"),
        action="help",
    )
    sent_msg = MagicMock(spec=discord.Message)
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch(
            "handlers.availability.mention.reply_mention_usage",
            new=AsyncMock(return_value=sent_msg),
        ) as mock_usage,
    ):
        await handle_mention_availability(bot=bot, context=context, args="help")

    assert get_mention_metric_command(context=context) == "availability.help"
    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=AVAILABILITY_COMMAND_DOCS,
        command_path="availability",
    )
    assert is_mention_command_succeeded(context=context) is True

    failed_ctx = _make_context()
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch("handlers.availability.mention.reply_mention_usage", new=AsyncMock(return_value=None)),
    ):
        await handle_mention_availability(bot=bot, context=failed_ctx, args="help")
    assert get_command_metric_outcome(target=failed_ctx) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=failed_ctx) is False


@pytest.mark.parametrize("action", ["edit", "special", "clear", "pause", "unpause"])
async def test_handle_mention_availability_redirects_mutation_subcommands(
    action: AvailabilityMentionAction,
) -> None:
    bot = _make_bot()
    context = _make_context()
    parsed = AvailabilityMentionParseResult(
        command=ParsedAvailabilityMentionCommand(action=action),
        action=action,
    )
    with patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)):
        await handle_mention_availability(bot=bot, context=context, args=f"{action} extra")

    assert get_mention_metric_command(context=context) == f"availability.{action}"
    assert is_mention_command_succeeded(context=context) is True
    assert context.reply.await_args.args == (format_mention_availability_redirect_message(action=action),)
    _assert_non_pinging_reply(context.reply)


async def test_handle_mention_availability_view_renders_public_utc_card_and_handles_errors() -> None:
    bot = _make_bot()
    context = _make_context(actor_id=222)
    target = _make_member(user_id=333, name="Bob")
    curr_time = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
    effective_view = EffectiveAvailabilityView(
        target_user_id=333,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=curr_time,
        display_timezone=get_timezone_info(iana="UTC", curr_time=curr_time),
        viewer_has_timezone=False,
        effective_days=(
            ProjectedDisplayDay(
                display_date=date(2026, 12, 10),
                windows=(ProjectedDisplayWindow(start_minute=1080, end_minute=1380),),
            ),
        ),
        forced_utc=True,
    )
    parsed = AvailabilityMentionParseResult(
        command=ParsedAvailabilityMentionCommand(action="view", target_member=target),
        action="view",
    )
    sent_msg = MagicMock(spec=discord.Message)
    context.reply = AsyncMock(return_value=sent_msg)

    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch(
            "handlers.availability.mention.load_availability_view",
            new=AsyncMock(return_value=effective_view),
        ) as mock_load,
        patch("handlers.availability.mention.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_mention_availability(bot=bot, context=context, args=f"view <@{target.id}>")

    mock_load.assert_awaited_once_with(
        target_user=target,
        viewer_user=context.author,
        force_utc=True,
        use_cache=True,
    )
    kwargs = _assert_non_pinging_reply(context.reply)
    view = kwargs["view"]
    assert isinstance(view, AvailabilityView)
    assert view.is_ephemeral is False
    assert view.message is sent_msg
    assert view.embed_color == EmbedColor.GOLD.hex_value
    assert is_mention_command_succeeded(context=context) is True
    view.stop()

    # Target without saved availability sends a plain non-pinging text reply without rendering a card.
    empty_ctx = _make_context(actor_id=222)
    empty_view = EffectiveAvailabilityView(
        target_user_id=333,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=False,
        updated_at=None,
        display_timezone=get_timezone_info(iana="UTC", curr_time=curr_time),
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=True,
    )
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch("handlers.availability.mention.load_availability_view", new=AsyncMock(return_value=empty_view)),
        patch("handlers.availability.mention.get_embed_color") as mock_color,
    ):
        await handle_mention_availability(bot=bot, context=empty_ctx, args=f"view <@{target.id}>")
    mock_color.assert_not_awaited()
    empty_kwargs = _assert_non_pinging_reply(empty_ctx.reply)
    assert empty_ctx.reply.await_args.args == ("<@333> hasn't set their availability yet.",)
    assert "view" not in empty_kwargs
    assert is_mention_command_succeeded(context=empty_ctx) is True

    # Target with paused availability sends a plain non-pinging paused message without rendering a card.
    paused_ctx = _make_context(actor_id=222)
    paused_view = EffectiveAvailabilityView(
        target_user_id=333,
        is_self=False,
        target_has_timezone=True,
        target_has_availability=True,
        updated_at=curr_time,
        display_timezone=get_timezone_info(iana="UTC", curr_time=curr_time),
        viewer_has_timezone=False,
        effective_days=(),
        forced_utc=True,
        target_is_paused=True,
    )
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch("handlers.availability.mention.load_availability_view", new=AsyncMock(return_value=paused_view)),
        patch("handlers.availability.mention.get_embed_color") as mock_color,
    ):
        await handle_mention_availability(bot=bot, context=paused_ctx, args=f"view <@{target.id}>")
    mock_color.assert_not_awaited()
    paused_kwargs = _assert_non_pinging_reply(paused_ctx.reply)
    assert paused_ctx.reply.await_args.args == ("<@333> has paused their availabilities.",)
    assert "view" not in paused_kwargs
    assert is_mention_command_succeeded(context=paused_ctx) is True

    # Send failure stops the view and marks ERROR.
    send_fail_ctx = _make_context(actor_id=222)
    send_fail_ctx.reply = AsyncMock(return_value=None)
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch("handlers.availability.mention.load_availability_view", new=AsyncMock(return_value=effective_view)),
        patch("handlers.availability.mention.get_embed_color", new=AsyncMock(return_value=EmbedColor.GOLD.hex_value)),
    ):
        await handle_mention_availability(bot=bot, context=send_fail_ctx, args="view")
    assert get_command_metric_outcome(target=send_fail_ctx) is MetricOutcome.ERROR
    assert is_mention_command_succeeded(context=send_fail_ctx) is False

    # Domain AvailabilityError -> REJECTED + formatted reply.
    err_ctx = _make_context(actor_id=222)
    domain_err = AvailabilityError.bot_target(user=target, action="view")
    with (
        patch("handlers.availability.mention.parse_availability_mention_args", new=AsyncMock(return_value=parsed)),
        patch("handlers.availability.mention.load_availability_view", new=AsyncMock(side_effect=domain_err)),
    ):
        await handle_mention_availability(bot=bot, context=err_ctx, args="view")
    assert get_command_metric_outcome(target=err_ctx) is MetricOutcome.REJECTED
    assert err_ctx.reply.await_args.args == (format_availability_error_message(error=domain_err),)
