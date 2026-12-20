"""Shared invocation helpers for cog unit tests."""

from collections.abc import Awaitable, Callable
from typing import Any, cast

from discord import app_commands
from discord.ext import commands


async def invoke_cog_command(
    command: app_commands.Command[Any, Any, Any] | commands.Command[Any, Any, Any],
    cog: commands.Cog,
    *args: Any,
    **kwargs: Any,
) -> Any:
    """Invokes a Cog command's underlying callback with `cog` bound.

    discord.py types `.callback` as a Union of bound and unbound signatures, which causes
    Pyright to reject direct `(cog, interaction/context, ...)` calls in unit tests.
    """
    callback = cast(Callable[..., Awaitable[Any]], command.callback)
    return await callback(cog, *args, **kwargs)
