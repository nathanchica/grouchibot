import logging
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from command_docs.profile import (
    PROFILE_COMMAND_DOCS,
    PROFILE_RESET_COMMAND_DOCS,
    PROFILE_SET_COMMAND_DOCS,
)
from data.metrics.constants import MetricOutcome
from handlers.common import get_command_metric_outcome, is_mention_command_succeeded
from handlers.profile import (
    MISSING_MEMBER_ERROR,
    NICK_FORBIDDEN_ERROR,
    RESET_ALL_FORBIDDEN_ERROR,
    handle_profile_reset_fields,
    handle_profile_reset_usage,
    handle_profile_set_bio,
    handle_profile_set_image,
    handle_profile_set_nick,
    handle_profile_set_usage,
    handle_profile_usage,
)
from services.profile.errors import ProfileError
from tests.handlers.helpers import assert_non_pinging_reply_text
from utils.constants import GUILD_ONLY_ERROR, RATE_LIMITED_ERROR
from views.profile.formatting import format_profile_error_message

_UNSET = object()


def _make_bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


def _make_context(*, bot_member: MagicMock | object | None = _UNSET) -> MagicMock:
    context = MagicMock(spec=commands.Context)
    context.author = MagicMock(spec=discord.Member)
    context.author.id = 222
    context.author.__str__ = lambda self: "admin#0001"
    context.message = MagicMock(spec=discord.Message)
    context.message.attachments = [MagicMock(spec=discord.Attachment)]
    context.guild = MagicMock(spec=discord.Guild)
    context.guild.id = 111
    if bot_member is _UNSET:
        me = MagicMock(spec=discord.Member)
        me.edit = AsyncMock()
        context.guild.me = me
    else:
        context.guild.me = bot_member
    context.reply = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return context


@pytest.mark.parametrize(
    ("handler_fn", "expected_doc", "expected_path"),
    [
        (handle_profile_usage, PROFILE_COMMAND_DOCS, "profile"),
        (handle_profile_set_usage, PROFILE_SET_COMMAND_DOCS, "profile set"),
        (handle_profile_reset_usage, PROFILE_RESET_COMMAND_DOCS, "profile reset"),
    ],
)
async def test_profile_usage_handlers_delegate_to_reply_admin_group_usage(
    handler_fn,
    expected_doc,
    expected_path: str,
):
    bot = _make_bot()
    context = _make_context()

    with patch("handlers.profile.reply_admin_group_usage", new=AsyncMock()) as mock_usage:
        await handler_fn(bot=bot, context=context)

    mock_usage.assert_awaited_once_with(
        bot=bot,
        context=context,
        doc=expected_doc,
        command_path=expected_path,
    )
    assert is_mention_command_succeeded(context=context) is False


@pytest.mark.parametrize(
    ("call_fn", "resolver_attr"),
    [
        (
            lambda bot, ctx: handle_profile_set_image(bot=bot, context=ctx, field_name="avatar", extra=None),
            "resolve_image_update",
        ),
        (lambda bot, ctx: handle_profile_set_nick(bot=bot, context=ctx, nickname="Bot"), "resolve_nickname_update"),
        (lambda bot, ctx: handle_profile_set_bio(bot=bot, context=ctx, bio="Hello"), "resolve_bio_update"),
        (lambda bot, ctx: handle_profile_reset_fields(bot=bot, context=ctx, fields=("avatar",), label="avatar"), None),
    ],
)
async def test_profile_handlers_return_early_when_unauthorized_or_missing_bot_member(
    call_fn,
    resolver_attr: str | None,
    caplog: pytest.LogCaptureFixture,
):
    bot = _make_bot()

    unauth_context = _make_context()
    with patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=False)) as mock_auth:
        await call_fn(bot, unauth_context)
    mock_auth.assert_awaited_once_with(context=unauth_context)
    unauth_context.guild.me.edit.assert_not_awaited()
    unauth_context.reply.assert_not_awaited()

    missing_context = _make_context(bot_member=None)
    with (
        caplog.at_level(logging.WARNING),
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_image_update", new=AsyncMock()) as mock_img_resolver,
        patch("handlers.profile.resolve_nickname_update") as mock_nick_resolver,
        patch("handlers.profile.resolve_bio_update") as mock_bio_resolver,
    ):
        await call_fn(bot, missing_context)

    assert assert_non_pinging_reply_text(missing_context) == MISSING_MEMBER_ERROR
    assert "Bot member missing from guild cache for server 111" in caplog.text
    if resolver_attr == "resolve_image_update":
        mock_img_resolver.assert_not_awaited()
    elif resolver_attr == "resolve_nickname_update":
        mock_nick_resolver.assert_not_called()
    elif resolver_attr == "resolve_bio_update":
        mock_bio_resolver.assert_not_called()


@pytest.mark.parametrize("field_name", ["avatar", "banner"])
async def test_handle_profile_set_image_success_and_validation_error(field_name: Literal["avatar", "banner"]):
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_image_update", new=AsyncMock(return_value=b"img-bytes")) as mock_resolve,
    ):
        await handle_profile_set_image(bot=bot, context=context, field_name=field_name, extra="ignored")

    mock_resolve.assert_awaited_once_with(
        attachments=context.message.attachments,
        extra="ignored",
        guild_id=111,
        field_name=field_name,
    )
    context.guild.me.edit.assert_awaited_once_with(
        **{field_name: b"img-bytes"},
        reason=f"Updated server {field_name} by admin#0001 (222)",
    )
    assert assert_non_pinging_reply_text(context) == f"Updated my {field_name} for this server."

    err_context = _make_context()
    profile_err = ProfileError.image_invalid_data()
    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch(
            "handlers.profile.resolve_image_update",
            new=AsyncMock(side_effect=profile_err),
        ),
    ):
        await handle_profile_set_image(bot=bot, context=err_context, field_name=field_name, extra=None)

    err_context.guild.me.edit.assert_not_awaited()
    assert assert_non_pinging_reply_text(err_context) == format_profile_error_message(error=profile_err)


async def test_handle_profile_set_nick_success_escapes_markdown_and_mentions():
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_nickname_update", return_value="Cool *Bot* @everyone") as mock_resolve,
    ):
        await handle_profile_set_nick(bot=bot, context=context, nickname="  Cool *Bot* @everyone  ")

    mock_resolve.assert_called_once_with(nickname="  Cool *Bot* @everyone  ")
    context.guild.me.edit.assert_awaited_once_with(
        nick="Cool *Bot* @everyone",
        reason="Updated server nickname by admin#0001 (222)",
    )
    assert (
        assert_non_pinging_reply_text(context)
        == "Updated my nickname for this server to **Cool \\*Bot\\* @\u200beveryone**."
    )
    assert is_mention_command_succeeded(context=context) is True


async def test_handle_profile_set_bio_success_omits_value_from_reply():
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_bio_update", return_value="Line 1\nLine 2") as mock_resolve,
    ):
        await handle_profile_set_bio(bot=bot, context=context, bio="  Line 1\r\nLine 2  ")

    mock_resolve.assert_called_once_with(bio="  Line 1\r\nLine 2  ")
    context.guild.me.edit.assert_awaited_once_with(
        bio="Line 1\nLine 2",
        reason="Updated server bio by admin#0001 (222)",
    )
    assert assert_non_pinging_reply_text(context) == "Updated my bio for this server."


@pytest.mark.parametrize(
    ("call_fn", "resolver_attr", "profile_err"),
    [
        (
            lambda bot, ctx: handle_profile_set_nick(bot=bot, context=ctx, nickname=None),
            "resolve_nickname_update",
            ProfileError.nickname_missing(max_length=32),
        ),
        (
            lambda bot, ctx: handle_profile_set_bio(bot=bot, context=ctx, bio=None),
            "resolve_bio_update",
            ProfileError.bio_missing(max_length=190),
        ),
    ],
)
async def test_profile_text_handlers_reply_on_validation_error(call_fn, resolver_attr: str, profile_err: ProfileError):
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch(f"handlers.profile.{resolver_attr}", side_effect=profile_err),
    ):
        await call_fn(bot, context)

    context.guild.me.edit.assert_not_awaited()
    assert assert_non_pinging_reply_text(context) == format_profile_error_message(error=profile_err)
    assert is_mention_command_succeeded(context=context) is False


@pytest.mark.parametrize(
    ("fields", "label", "expected_edit_kwargs"),
    [
        (("avatar",), "avatar", {"avatar": None}),
        (("banner",), "banner", {"banner": None}),
        (("nick",), "nickname", {"nick": None}),
        (("bio",), "bio", {"bio": None}),
        (("nick", "avatar", "banner", "bio"), "profile", {"nick": None, "avatar": None, "banner": None, "bio": None}),
    ],
)
async def test_handle_profile_reset_fields_success(
    fields: tuple[Literal["nick", "avatar", "banner", "bio"], ...],
    label: str,
    expected_edit_kwargs: dict[str, None],
):
    bot = _make_bot()
    context = _make_context()

    with patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)):
        await handle_profile_reset_fields(bot=bot, context=context, fields=fields, label=label)

    context.guild.me.edit.assert_awaited_once_with(
        **expected_edit_kwargs,
        reason=f"Reset server {label} by admin#0001 (222)",
    )
    assert assert_non_pinging_reply_text(context) == f"Reset my {label} to the global default for this server."


@pytest.mark.parametrize(
    ("call_fn", "expected_forbidden_message"),
    [
        (
            lambda bot, ctx: handle_profile_set_image(bot=bot, context=ctx, field_name="avatar", extra=None),
            "I don't have permission to update my avatar in this server.",
        ),
        (
            lambda bot, ctx: handle_profile_set_image(bot=bot, context=ctx, field_name="banner", extra=None),
            "I don't have permission to update my banner in this server.",
        ),
        (
            lambda bot, ctx: handle_profile_set_nick(bot=bot, context=ctx, nickname="NewBot"),
            NICK_FORBIDDEN_ERROR,
        ),
        (
            lambda bot, ctx: handle_profile_set_bio(bot=bot, context=ctx, bio="Hello"),
            "I don't have permission to update my bio in this server.",
        ),
        (
            lambda bot, ctx: handle_profile_reset_fields(bot=bot, context=ctx, fields=("nick",), label="nickname"),
            NICK_FORBIDDEN_ERROR,
        ),
        (
            lambda bot, ctx: handle_profile_reset_fields(bot=bot, context=ctx, fields=("avatar",), label="avatar"),
            "I don't have permission to reset my avatar in this server.",
        ),
        (
            lambda bot, ctx: handle_profile_reset_fields(
                bot=bot,
                context=ctx,
                fields=("nick", "avatar", "banner", "bio"),
                label="profile",
            ),
            RESET_ALL_FORBIDDEN_ERROR,
        ),
    ],
)
async def test_profile_handlers_handle_forbidden_errors(call_fn, expected_forbidden_message: str):
    bot = _make_bot()
    context = _make_context()
    context.guild.me.edit = AsyncMock(
        side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
    )

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_image_update", new=AsyncMock(return_value=b"img")),
        patch("handlers.profile.resolve_nickname_update", return_value="NewBot"),
        patch("handlers.profile.resolve_bio_update", return_value="Hello"),
    ):
        await call_fn(bot, context)

    assert assert_non_pinging_reply_text(context) == expected_forbidden_message
    assert is_mention_command_succeeded(context=context) is False


@pytest.mark.parametrize(
    ("status", "expected_message"),
    [
        (429, RATE_LIMITED_ERROR),
        (500, "Couldn't update my server profile because of a Discord API error. Please try again."),
    ],
)
async def test_profile_handlers_handle_http_exceptions(status: int, expected_message: str):
    bot = _make_bot()
    context = _make_context()
    context.guild.me.edit = AsyncMock(
        side_effect=discord.HTTPException(MagicMock(status=status, reason="Error"), "Discord HTTP error")
    )

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_image_update", new=AsyncMock(return_value=b"img")),
    ):
        await handle_profile_set_image(bot=bot, context=context, field_name="avatar", extra=None)

    assert assert_non_pinging_reply_text(context) == expected_message
    assert is_mention_command_succeeded(context=context) is False


async def test_profile_handlers_reject_missing_guild_when_auth_guard_bypassed():
    bot = _make_bot()
    context = _make_context()
    context.guild = None

    with patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)):
        await handle_profile_set_image(bot=bot, context=context, field_name="avatar", extra=None)

    assert assert_non_pinging_reply_text(context) == GUILD_ONLY_ERROR
    assert get_command_metric_outcome(target=context) is MetricOutcome.REJECTED
    assert is_mention_command_succeeded(context=context) is False


async def test_profile_handlers_reject_invalid_or_empty_runtime_fields():
    bot = _make_bot()
    context = _make_context()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        patch("handlers.profile.resolve_image_update", new=AsyncMock(return_value=b"img")),
        pytest.raises(AssertionError),
    ):
        await handle_profile_set_image(
            bot=bot,
            context=context,
            field_name=cast(Any, "invalid_field"),
            extra=None,
        )
    context.guild.me.edit.assert_not_awaited()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        pytest.raises(AssertionError),
    ):
        await handle_profile_reset_fields(
            bot=bot,
            context=context,
            fields=cast(Any, ("invalid_field",)),
            label="invalid",
        )
    context.guild.me.edit.assert_not_awaited()

    with (
        patch("handlers.profile.is_authorized_admin", new=AsyncMock(return_value=True)),
        pytest.raises(ValueError, match="At least one profile field must be specified"),
    ):
        await handle_profile_reset_fields(
            bot=bot,
            context=context,
            fields=(),
            label="empty",
        )
    context.guild.me.edit.assert_not_awaited()
