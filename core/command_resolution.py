from datetime import datetime
from typing import TypeGuard

import discord
from discord.ext import commands

from data.metrics.constants import MetricUserType
from handlers.common import get_mention_metric_command
from services.metrics import to_metric_actor_type
from utils.metrics import normalize_metric_segment, record_actor_activity

# Discord application command option types whose payload nests further options.
# See https://discord.com/developers/docs/interactions/application-commands#application-command-object-application-command-option-type
_OPTION_TYPE_SUB_COMMAND = 1
_OPTION_TYPE_SUB_COMMAND_GROUP = 2
_NESTING_OPTION_TYPES = (_OPTION_TYPE_SUB_COMMAND, _OPTION_TYPE_SUB_COMMAND_GROUP)

_UNKNOWN_COMMAND_NAME = "unknown"


def _is_non_blank_str(value: object) -> TypeGuard[str]:
    """Returns True only for strings containing at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def _is_nesting_option(option: object) -> TypeGuard[dict[str, object]]:
    """Returns True if `option` is a sub-command or sub-command-group payload (it holds more options)."""
    return isinstance(option, dict) and option.get("type") in _NESTING_OPTION_TYPES


def interaction_timing_key(interaction: discord.Interaction) -> int:
    """Returns a key identifying `interaction`, for tracking per-command start times.

    Uses the interaction's integer snowflake id when available; otherwise falls back to the
    object's in-memory identity so timing still works for mocks or malformed interactions.

    Examples:
        id=42                      -> 42
        id=None / id=True / no id  -> id(interaction)  (bools are rejected despite being ints)
    """
    raw_id = getattr(interaction, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return id(interaction)


def resolve_interaction_command_name(interaction: discord.Interaction) -> str:
    """Returns the metric-safe name of the slash command invoked by `interaction`.

    Resolution order:
      1. `interaction.command.qualified_name` (set when discord.py matched a registered command).
      2. The raw `interaction.data` payload: the top-level command name followed by any leading
         sub-command / sub-command-group names, joined with dots.
      3. `"unknown"` if neither source yields a name.

    The result always passes through `normalize_metric_segment` (lowercased, spaces -> dots).

    Examples:
        command.qualified_name "Party Add"                  -> "party.add"
        data {"name": "party", "options": [
            {"type": 1, "name": "add", "options": [...]}]}  -> "party.add"
        data {"name": "ping"}                               -> "ping"
        no command and no data                              -> "unknown"
    """
    qualified_name = getattr(getattr(interaction, "command", None), "qualified_name", None)
    if _is_non_blank_str(qualified_name):
        return normalize_metric_segment(raw=qualified_name)

    payload = getattr(interaction, "data", None)
    if isinstance(payload, dict):
        name_parts: list[str] = []
        command_name = payload.get("name")
        if _is_non_blank_str(command_name):
            name_parts.append(command_name.strip())
            # Walk down sub-command groups / sub-commands. Discord only allows one nested
            # branch per invocation, so only the first option can be a nesting one.
            nested_options = payload.get("options")
            while isinstance(nested_options, list) and nested_options:
                first_option = nested_options[0]
                if not _is_nesting_option(first_option):
                    break
                subcommand_name = first_option.get("name")
                if _is_non_blank_str(subcommand_name):
                    name_parts.append(subcommand_name.strip())
                nested_options = first_option.get("options")
        if name_parts:
            return normalize_metric_segment(raw=".".join(name_parts))
    return _UNKNOWN_COMMAND_NAME


def extract_interaction_option_value(*, interaction: discord.Interaction, option_name: str) -> object | None:
    """Returns the value of the leaf option named `option_name` from `interaction.data`, or `None`.

    Descends through sub-commands / sub-command groups first, then searches the innermost
    option list. Returns `None` if the payload is malformed or the option is absent.

    Examples:
        data {"name": "poll", "options": [{"name": "public", "value": True}]}
            option_name="public" -> True
        data {"name": "party", "options": [{"type": 1, "name": "add",
              "options": [{"name": "user", "value": 123}]}]}
            option_name="user"   -> 123
        data {"name": "ping"}, option_name="public" -> None
    """
    payload = getattr(interaction, "data", None)
    if not isinstance(payload, dict):
        return None
    current_options = payload.get("options")
    while isinstance(current_options, list) and current_options:
        first_option = current_options[0]
        if _is_nesting_option(first_option):
            current_options = first_option.get("options")
            continue
        for option in current_options:
            if isinstance(option, dict) and option.get("name") == option_name:
                return option.get("value")
        break
    return None


def resolve_mention_command_name(context: commands.Context) -> str:
    """Returns the metric-safe command name for a mention-triggered (prefix-style) command.

    Resolution order:
      1. A custom metric name registered for the mention command (`get_mention_metric_command`).
      2. `context.command.qualified_name`.
      3. `"unknown"`.

    Examples:
        custom metric name "Custom Name"    -> "custom.name"
        command qualified_name "party add"  -> "party.add"
        no command / blank qualified_name   -> "unknown"
    """
    custom_name = get_mention_metric_command(context=context)
    if custom_name is not None:
        return normalize_metric_segment(raw=custom_name)
    qualified_name = getattr(getattr(context, "command", None), "qualified_name", None)
    if _is_non_blank_str(qualified_name):
        return normalize_metric_segment(raw=qualified_name)
    return _UNKNOWN_COMMAND_NAME


def record_actor_if_guild_human(*, guild_id: int | None, user: object, user_type: MetricUserType) -> None:
    """Records activity for `user` in the guild, skipping anyone who shouldn't be counted.

    Silently does nothing when:
      - `guild_id` is `None` (e.g. a DM),
      - `user` is `None` or a bot (`user.bot is True`),
      - `user.id` is not a positive, non-bool int.

    Examples:
        guild_id=None, user=member    -> no-op (DM)
        guild_id=1, user=bot_member   -> no-op (bot)
        guild_id=1, user=member(id=5) -> activity recorded for server 1, user 5
    """
    if guild_id is None or user is None or getattr(user, "bot", False) is True:
        return
    user_id = getattr(user, "id", None)
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        record_actor_activity(
            server_id=guild_id,
            user_id=user_id,
            user_type=to_metric_actor_type(user_type=user_type),
        )


def resolve_guild_id(interaction: discord.Interaction) -> int | None:
    """Returns the guild ID for `interaction`, preferring `interaction.guild.id` over the raw `guild_id` payload."""
    guild = getattr(interaction, "guild", None)
    guild_id = getattr(guild, "id", None)
    if guild_id is not None:
        return guild_id
    raw_guild_id = getattr(interaction, "guild_id", None)
    if isinstance(raw_guild_id, int) and not isinstance(raw_guild_id, bool):
        return raw_guild_id
    return None


def resolve_channel_id(interaction: discord.Interaction) -> int | None:
    """Returns the channel ID for `interaction`, preferring `interaction.channel.id` over `interaction.channel_id`."""
    channel = getattr(interaction, "channel", None)
    channel_id = getattr(channel, "id", None)
    # Check for a positive non-bool int so mock channel objects do not mask an integer channel_id.
    if isinstance(channel_id, int) and not isinstance(channel_id, bool) and channel_id > 0:
        return channel_id
    raw_channel_id = getattr(interaction, "channel_id", None)
    if isinstance(raw_channel_id, int) and not isinstance(raw_channel_id, bool) and raw_channel_id > 0:
        return raw_channel_id
    return None


def is_edited_message(context: commands.Context) -> bool:
    """Returns whether the context's source message has been edited (used to force member refreshes)."""
    return isinstance(getattr(getattr(context, "message", None), "edited_at", None), datetime)
