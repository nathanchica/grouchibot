import discord
from discord.ext import commands

from data.metrics.constants import MetricUserType
from handlers.common import get_mention_metric_command
from services.metrics import to_metric_actor_type
from utils.metrics import normalize_metric_segment, record_actor_activity


def interaction_timing_key(interaction: discord.Interaction) -> int:
    raw_id = getattr(interaction, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return id(interaction)


def resolve_interaction_command_name(interaction: discord.Interaction) -> str:
    qualified = getattr(getattr(interaction, "command", None), "qualified_name", None)
    if isinstance(qualified, str) and qualified.strip():
        return normalize_metric_segment(raw=qualified)
    data = getattr(interaction, "data", None)
    if isinstance(data, dict):
        parts: list[str] = []
        top_name = data.get("name")
        if isinstance(top_name, str) and top_name.strip():
            parts.append(top_name.strip())
            options = data.get("options")
            while isinstance(options, list) and options:
                first = options[0]
                if not isinstance(first, dict) or first.get("type") not in (1, 2):
                    break
                sub_name = first.get("name")
                if isinstance(sub_name, str) and sub_name.strip():
                    parts.append(sub_name.strip())
                options = first.get("options")
        if parts:
            return normalize_metric_segment(raw=".".join(parts))
    return "unknown"


def extract_interaction_option_value(*, interaction: discord.Interaction, option_name: str) -> object | None:
    """Returns the leaf option value named `option_name` from `interaction.data`, or `None`."""
    data = getattr(interaction, "data", None)
    if not isinstance(data, dict):
        return None
    options = data.get("options")
    while isinstance(options, list) and options:
        first = options[0]
        if isinstance(first, dict) and first.get("type") in (1, 2):
            options = first.get("options")
            continue
        for option in options:
            if isinstance(option, dict) and option.get("name") == option_name:
                return option.get("value")
        break
    return None


def resolve_mention_command_name(context: commands.Context) -> str:
    custom = get_mention_metric_command(context=context)
    if custom is not None:
        return normalize_metric_segment(raw=custom)
    qualified = getattr(getattr(context, "command", None), "qualified_name", None)
    if isinstance(qualified, str) and qualified.strip():
        return normalize_metric_segment(raw=qualified)
    return "unknown"


def record_actor_if_guild_human(*, guild_id: int | None, user: object, user_type: MetricUserType) -> None:
    if guild_id is None or user is None or getattr(user, "bot", False) is True:
        return
    user_id = getattr(user, "id", None)
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        record_actor_activity(
            server_id=guild_id,
            user_id=user_id,
            user_type=to_metric_actor_type(user_type=user_type),
        )
