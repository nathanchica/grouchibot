"""Shared assertion helpers for handler unit tests."""

from unittest.mock import AsyncMock, MagicMock

import discord


def assert_allowed_mentions_none(mock_call: AsyncMock) -> dict[str, object]:
    """Asserts an awaited Discord reply/edit call suppressed all mentions and returns its kwargs."""
    assert mock_call.await_args is not None
    kwargs = dict(mock_call.await_args.kwargs)
    allowed = kwargs["allowed_mentions"]
    assert isinstance(allowed, discord.AllowedMentions)
    assert not allowed.everyone
    assert not allowed.users
    assert not allowed.roles
    return kwargs


def assert_non_pinging_reply(context: MagicMock) -> tuple[tuple[object, ...], dict[str, object]]:
    """Asserts `context.reply` was awaited once without pings and returns `(args, kwargs)`."""
    context.reply.assert_awaited_once()
    assert context.reply.await_args is not None
    args = tuple(context.reply.await_args.args)
    kwargs = assert_allowed_mentions_none(context.reply)
    assert kwargs["mention_author"] is False
    return args, kwargs


def assert_non_pinging_reply_text(context: MagicMock) -> str:
    """Asserts `context.reply` was awaited once with a non-pinging text message and returns it."""
    args, _kwargs = assert_non_pinging_reply(context)
    assert args and isinstance(args[0], str)
    return args[0]
