import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Final, Protocol

import discord
from discord import app_commands
from discord.ext import commands

from data.common.errors import is_database_error
from data.metrics.constants import MetricOutcome
from data.party.constants import PartyAccess
from data.server_config.models import ServerConfig
from domain.errors import AdminPermissionError
from services.common import authorize_server_admin, get_embed_color
from services.context import GuildContext
from utils.constants import ADMIN_PERMISSION_ERROR, GUILD_ONLY_ERROR, SERVER_CONFIG_LOAD_ERROR
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.interactions import (
    get_interaction_deferred_mode,
    send_deferred_ephemeral_notice,
    send_non_pinging_reply,
)
from utils.metrics import get_target_metric_metadata, set_target_metric_metadata

logger = logging.getLogger(__name__)

_MENTION_COMMAND_SUCCEEDED_ATTR: Final[str] = "_grouchibot_mention_succeeded"
_MENTION_METRIC_COMMAND_ATTR: Final[str] = "_grouchibot_mention_metric_command"
_COMMAND_METRIC_OUTCOME_KEY: Final[str] = "_grouchibot_command_metric_outcome"

# Reserve 0.75s for interaction_check restriction lookups so the combined autocomplete budget stays at 2.0s.
AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS: Final[float] = 1.25
MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH: Final[int] = 100
MAX_AUTOCOMPLETE_CHOICES: Final[int] = 25


class AliasedAutocompleteEntry(Protocol):
    """Minimal projection for building `alias [🔒] - Name` autocomplete choices."""

    @property
    def alias(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def access(self) -> PartyAccess: ...


def mark_mention_command_succeeded(*, context: commands.Context) -> None:
    """Marks `context` as having completed a mention command successfully."""
    setattr(context, _MENTION_COMMAND_SUCCEEDED_ATTR, True)


def is_mention_command_succeeded(*, context: commands.Context) -> bool:
    """Returns True when a mention command handler marked `context` as succeeded."""
    return getattr(context, _MENTION_COMMAND_SUCCEEDED_ATTR, False) is True


def set_mention_metric_command(*, context: commands.Context, command_key: str) -> None:
    """Sets a normalized metric command label (e.g. `party.join`) on `context`."""
    setattr(context, _MENTION_METRIC_COMMAND_ATTR, command_key)


def get_mention_metric_command(*, context: commands.Context) -> str | None:
    """Returns any custom metric command label attached to `context`."""
    value = getattr(context, _MENTION_METRIC_COMMAND_ATTR, None)
    return value if isinstance(value, str) and value else None


def set_command_metric_outcome(
    *,
    target: commands.Context | discord.Interaction,
    outcome: MetricOutcome,
) -> None:
    """Attaches a `MetricOutcome` to a command context or slash interaction."""
    set_target_metric_metadata(target=target, key=_COMMAND_METRIC_OUTCOME_KEY, value=outcome)


def get_command_metric_outcome(
    *,
    target: commands.Context | discord.Interaction,
) -> MetricOutcome | None:
    """Returns any explicit `MetricOutcome` attached to `target`."""
    value = get_target_metric_metadata(target=target, key=_COMMAND_METRIC_OUTCOME_KEY)
    return value if isinstance(value, MetricOutcome) else None


def mark_command_error_outcome(
    *,
    target: commands.Context | discord.Interaction,
    exc: BaseException,
) -> None:
    """Marks `target` with `DB_ERROR` for database errors or `ERROR` otherwise."""
    outcome = MetricOutcome.DB_ERROR if is_database_error(exc=exc) else MetricOutcome.ERROR
    set_command_metric_outcome(target=target, outcome=outcome)


async def run_autocomplete_lookup[T](
    *,
    interaction: discord.Interaction,
    lookup: Awaitable[T],
    log: logging.Logger,
    description: str,
    ignored_exceptions: tuple[type[BaseException], ...] = (),
    timeout: float | None = None,
) -> T | None:
    """Runs an autocomplete lookup within the timeout budget, returning None on timeout or error."""
    resolved_timeout = AUTOCOMPLETE_LOOKUP_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        return await asyncio.wait_for(lookup, timeout=resolved_timeout)
    except TimeoutError as err:
        mark_command_error_outcome(target=interaction, exc=err)
        # Log as warning without traceback so DB cold-start timeouts avoid error webhook alerts.
        log.warning("Timed out loading %s", description)
        return None
    except Exception as err:
        if ignored_exceptions and isinstance(err, ignored_exceptions):
            return None
        mark_command_error_outcome(target=interaction, exc=err)
        log.warning("Failed to load %s", description, exc_info=True)
        return None


async def run_guild_autocomplete_lookup[T](
    *,
    interaction: discord.Interaction,
    log: logging.Logger,
    description: str | Callable[[GuildContext], str],
    loader: Callable[[GuildContext], Awaitable[T]],
    ignored_exceptions: tuple[type[BaseException], ...] = (),
    timeout: float | None = None,
) -> T | None:
    """Extracts `GuildContext` and runs a timed autocomplete lookup, returning None on DMs or errors."""
    try:
        ctx = GuildContext.from_interaction(interaction=interaction)
    except ValueError:
        return None

    resolved_description = description(ctx) if callable(description) else description
    return await run_autocomplete_lookup(
        interaction=interaction,
        lookup=loader(ctx),
        log=log,
        description=resolved_description,
        ignored_exceptions=ignored_exceptions,
        timeout=timeout,
    )


def truncate_autocomplete_label(
    *,
    label: str,
    max_length: int = MAX_AUTOCOMPLETE_CHOICE_NAME_LENGTH,
) -> str:
    """Caps an autocomplete choice label at Discord's 100-character limit with an ellipsis."""
    if isinstance(max_length, bool) or max_length <= 0:
        raise ValueError("max_length must be positive")
    if len(label) <= max_length:
        return label
    if max_length == 1:
        return "…"
    return f"{label[: max_length - 1]}…"


def build_autocomplete_choice(*, name: str, value: str) -> app_commands.Choice[str]:
    """Builds a `Choice` whose display label is capped at Discord's 100-character limit."""
    return app_commands.Choice(name=truncate_autocomplete_label(label=name), value=value)


def build_aliased_autocomplete_choices(
    *,
    entries: Sequence[AliasedAutocompleteEntry],
    limit: int = MAX_AUTOCOMPLETE_CHOICES,
) -> list[app_commands.Choice[str]]:
    """Builds up to 25 Discord autocomplete choices displaying `alias [🔒] - Name`."""
    if isinstance(limit, bool) or limit <= 0:
        return []
    effective_limit = min(limit, MAX_AUTOCOMPLETE_CHOICES)
    choices: list[app_commands.Choice[str]] = []
    for entry in entries[:effective_limit]:
        lock = " 🔒" if entry.access == PartyAccess.PRIVATE else ""
        choices.append(build_autocomplete_choice(name=f"{entry.alias}{lock} - {entry.name}", value=entry.alias))
    return choices


def extract_namespace_user_id(*, interaction: discord.Interaction, param_name: str = "user") -> int | None:
    """Extracts a Discord user ID from an autocomplete interaction namespace parameter, or None."""
    raw = getattr(getattr(interaction, "namespace", None), param_name, None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.isdigit():
            return int(stripped)
        return None
    raw_id = getattr(raw, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return None


async def validate_interaction_guild(*, interaction: discord.Interaction) -> bool:
    """Validates that a slash interaction occurred within a server."""
    if interaction.guild is None:
        set_command_metric_outcome(target=interaction, outcome=MetricOutcome.REJECTED)
        is_done = getattr(interaction.response, "is_done", None)
        if callable(is_done) and is_done() is True:
            await send_deferred_ephemeral_notice(
                interaction=interaction,
                message=GUILD_ONLY_ERROR,
                deferred_mode=get_interaction_deferred_mode(interaction=interaction),
            )
        else:
            await interaction.response.send_message(GUILD_ONLY_ERROR, ephemeral=True)
        return False
    return True


async def require_mention_guild(*, context: commands.Context) -> discord.Guild | None:
    """Validates that a mention command occurred within a server and returns its Guild, or None."""
    guild = context.guild
    if guild is None:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
        return None
    return guild


async def validate_mention_guild(*, context: commands.Context) -> bool:
    """Validates that a mention command occurred within a server."""
    return await require_mention_guild(context=context) is not None


async def authorize_guild_admin_server_config(
    *,
    context: commands.Context,
) -> ServerConfig | None:
    """Validates guild context and server admin access, returning the ServerConfig or None."""
    guild = await require_mention_guild(context=context)
    if guild is None:
        return None

    try:
        return await authorize_server_admin(
            guild_id=guild.id,
            user=context.author,
        )
    except AdminPermissionError:
        set_command_metric_outcome(target=context, outcome=MetricOutcome.REJECTED)
        await send_non_pinging_reply(context=context, message=ADMIN_PERMISSION_ERROR)
        return None
    except Exception as err:
        if is_database_error(exc=err):
            raise
        set_command_metric_outcome(target=context, outcome=MetricOutcome.ERROR)
        logger.exception("Failed to load server config for server %s", guild.id)
        await send_non_pinging_reply(context=context, message=SERVER_CONFIG_LOAD_ERROR)
        return None


async def is_authorized_admin(
    *,
    context: commands.Context,
) -> bool:
    """Validates guild context and server admin authorization."""
    return await authorize_guild_admin_server_config(context=context) is not None


async def reply_mention_usage(
    *,
    bot: commands.Bot,
    context: commands.Context,
    doc: CommandDoc,
    command_path: str | None = None,
) -> discord.Message | None:
    """Replies with the tree-formatted usage embed for a mention command, group, or top-level help."""
    color = await get_embed_color(
        guild_id=context.guild.id if context.guild is not None else None,
    )
    embed = build_command_usage_embed(
        doc=doc,
        bot_label=get_bot_mention_label(bot=bot, guild=context.guild),
        command_path=command_path,
        color=color,
    )
    return await send_non_pinging_reply(context=context, embed=embed)


async def reply_admin_group_usage(
    *,
    bot: commands.Bot,
    context: commands.Context,
    doc: CommandDoc,
    command_path: str,
) -> None:
    """Authorizes server admin access and replies with a tree-formatted usage embed."""
    config = await authorize_guild_admin_server_config(context=context)
    if config is None:
        return
    embed = build_command_usage_embed(
        doc=doc,
        bot_label=get_bot_mention_label(bot=bot, guild=context.guild),
        command_path=command_path,
        color=config.embed_color.hex_value,
    )
    await send_non_pinging_reply(context=context, embed=embed)
