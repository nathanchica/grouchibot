"""Unit tests for shared config mutation helpers."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import NoResultFound

from data.guild_applications import executors
from data.guild_applications.config_mutations.common import (
    ReloadedGuildConfig,
    find_guild_in_config,
    reload_config_and_guild,
    require_immutable_channel_transition,
    require_reloaded_config,
)
from data.guild_applications.errors import GuildApplicationChannelImmutableError
from tests.data.guild_applications.cache.helpers import make_config, make_guild


def test_require_immutable_channel_transition():
    # Unbound slots can transition freely, and bound slots accept setting the same ID.
    require_immutable_channel_transition(slot="open_channel_id", current_channel_id=None, requested_channel_id=100)
    require_immutable_channel_transition(slot="open_channel_id", current_channel_id=100, requested_channel_id=100)

    with pytest.raises(GuildApplicationChannelImmutableError) as exc_change:
        require_immutable_channel_transition(slot="open_channel_id", current_channel_id=100, requested_channel_id=200)
    assert exc_change.value.channel_slot == "open_channel_id"
    assert exc_change.value.current_channel_id == 100
    assert exc_change.value.requested_channel_id == 200

    with pytest.raises(GuildApplicationChannelImmutableError) as exc_clear:
        require_immutable_channel_transition(slot="open_channel_id", current_channel_id=100, requested_channel_id=None)
    assert exc_clear.value.requested_channel_id is None


def test_find_guild_in_config_and_require_reloaded_config():
    guild = make_guild(guild_config_id=7, server_id=100)
    cfg = make_config(server_id=100, guilds=[guild])

    assert find_guild_in_config(config=None, guild_config_id=7) is None
    assert find_guild_in_config(config=cfg, guild_config_id=999) is None
    assert find_guild_in_config(config=cfg, guild_config_id=7) is guild

    assert require_reloaded_config(config=cfg, server_id=100) is cfg
    with pytest.raises(NoResultFound, match="server_id=100"):
        require_reloaded_config(config=None, server_id=100)


async def test_reload_config_and_guild_clones_and_guards_missing(monkeypatch: pytest.MonkeyPatch):
    session = MagicMock()
    session.expire_all = MagicMock()

    guild = make_guild(guild_config_id=5, server_id=100)
    cfg = make_config(server_id=100, guilds=[guild])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))

    reloaded = await reload_config_and_guild(
        session=session,
        server_id=100,
        guild_config_id=5,
        missing_guild_message="Guild missing",
    )
    assert isinstance(reloaded, ReloadedGuildConfig)
    assert reloaded.config is cfg
    assert reloaded.guild.id == 5
    assert reloaded.guild is not guild
    session.expire_all.assert_called_once()

    with pytest.raises(NoResultFound, match="Guild missing"):
        await reload_config_and_guild(
            session=session,
            server_id=100,
            guild_config_id=999,
            missing_guild_message="Guild missing",
        )

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=None))
    with pytest.raises(NoResultFound, match="server_id=100"):
        await reload_config_and_guild(
            session=session,
            server_id=100,
            guild_config_id=5,
            missing_guild_message="Guild missing",
        )
