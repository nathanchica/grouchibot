from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import discord
import pytest
from discord.ext import commands

from core.command_resolution import (
    extract_interaction_option_value,
    interaction_timing_key,
    record_actor_if_guild_human,
    resolve_channel_id,
    resolve_guild_id,
    resolve_interaction_command_name,
    resolve_mention_command_name,
)
from data.metrics.constants import MetricUserType
from handlers.common import set_mention_metric_command


def _interaction(*, id: object = 1, command_name: object = None, data: object = None) -> discord.Interaction:
    command = SimpleNamespace(qualified_name=command_name) if command_name is not None else None
    return cast(discord.Interaction, SimpleNamespace(id=id, command=command, data=data))


def _context(*, command: object = None) -> commands.Context[Any]:
    return cast(commands.Context[Any], SimpleNamespace(command=command))


def test_interaction_timing_key_uses_int_id_and_falls_back_to_object_identity():
    interaction = _interaction(id=42)
    assert interaction_timing_key(interaction) == 42

    for bad_id in (True, "42", None):
        interaction = _interaction(id=bad_id)
        assert interaction_timing_key(interaction) == id(interaction)


@pytest.mark.parametrize(
    ("command_name", "data", "expected"),
    [
        ("party add", None, "party.add"),
        (None, {"name": "party", "options": [{"type": 1, "name": "add", "options": []}]}, "party.add"),
        (
            None,
            {"name": "config", "options": [{"type": 2, "name": "role", "options": [{"type": 1, "name": "set"}]}]},
            "config.role.set",
        ),
        (None, {"name": "help", "options": [{"type": 3, "name": "topic", "value": "x"}]}, "help"),
        ("   ", {"name": "time"}, "time"),
        (None, {"options": []}, "unknown"),
        (None, None, "unknown"),
    ],
)
def test_resolve_interaction_command_name(command_name: object, data: object, expected: str):
    assert resolve_interaction_command_name(_interaction(command_name=command_name, data=data)) == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (None, None),
        ({}, None),
        ({"options": [{"name": "public", "type": 5, "value": True}]}, True),
        ({"options": [{"type": 1, "name": "view", "options": [{"name": "public", "type": 5, "value": False}]}]}, False),
        (
            {"options": [{"type": 2, "name": "g", "options": [{"type": 1, "name": "s", "options": []}]}]},
            None,
        ),
        ({"options": [{"name": "other", "type": 3, "value": "x"}]}, None),
    ],
)
def test_extract_interaction_option_value(data: object, expected: object):
    interaction = _interaction(data=data)
    assert extract_interaction_option_value(interaction=interaction, option_name="public") == expected


def test_resolve_mention_command_name_prefers_custom_then_qualified_then_unknown():
    context = _context(command=SimpleNamespace(qualified_name="Party Add"))
    assert resolve_mention_command_name(context) == "party.add"

    set_mention_metric_command(context=context, command_key="Custom Name")
    assert resolve_mention_command_name(context) == "custom.name"

    assert resolve_mention_command_name(_context(command=None)) == "unknown"
    assert resolve_mention_command_name(_context(command=SimpleNamespace(qualified_name=" "))) == "unknown"


@pytest.mark.parametrize(
    ("guild_id", "user"),
    [
        (None, SimpleNamespace(id=5, bot=False)),
        (1, None),
        (1, SimpleNamespace(id=5, bot=True)),
        (1, SimpleNamespace(id=0, bot=False)),
        (1, SimpleNamespace(id=True, bot=False)),
        (1, SimpleNamespace(bot=False)),
    ],
)
def test_record_actor_if_guild_human_skips_invalid_actors(guild_id: int | None, user: object):
    with patch("core.command_resolution.record_actor_activity") as mock_record:
        record_actor_if_guild_human(guild_id=guild_id, user=user, user_type=MetricUserType.REGULAR)
    mock_record.assert_not_called()


def test_record_actor_if_guild_human_records_human_guild_users():
    with patch("core.command_resolution.record_actor_activity") as mock_record:
        record_actor_if_guild_human(
            guild_id=1,
            user=SimpleNamespace(id=5, bot=False),
            user_type=MetricUserType.REGULAR,
        )
    mock_record.assert_called_once()
    assert mock_record.call_args.kwargs["server_id"] == 1
    assert mock_record.call_args.kwargs["user_id"] == 5


@pytest.mark.parametrize(
    ("guild_id_attr", "raw_guild_id", "expected"),
    [
        (111, 999, 111),
        (None, 222, 222),
        (None, True, None),
        (None, "222", None),
        (None, None, None),
    ],
)
def test_resolve_guild_id(guild_id_attr: int | None, raw_guild_id: object, expected: int | None):
    interaction = MagicMock(spec=discord.Interaction)
    if guild_id_attr is None:
        interaction.guild = None
    else:
        interaction.guild = MagicMock(spec=discord.Guild)
        interaction.guild.id = guild_id_attr
    interaction.guild_id = raw_guild_id

    assert resolve_guild_id(interaction) == expected


@pytest.mark.parametrize(
    ("channel_id_attr", "raw_channel_id", "expected"),
    [
        (456, 789, 456),
        (None, 789, 789),
        (True, 789, 789),
        (0, 789, 789),
        (-1, 789, 789),
        (None, True, None),
        (None, "789", None),
        (None, 0, None),
        (None, -5, None),
        (None, None, None),
    ],
)
def test_resolve_channel_id(channel_id_attr: object, raw_channel_id: object, expected: int | None):
    interaction = MagicMock(spec=discord.Interaction)
    if channel_id_attr is None:
        interaction.channel = None
    else:
        interaction.channel = MagicMock(spec=discord.TextChannel)
        interaction.channel.id = channel_id_attr
    interaction.channel_id = raw_channel_id

    assert resolve_channel_id(interaction) == expected
