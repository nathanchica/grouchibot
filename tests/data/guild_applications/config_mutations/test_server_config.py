"""Unit tests for server-level guild applications config mutations."""

from unittest.mock import AsyncMock

import pytest

from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import (
    clone_server_application_guild,
    get_guild_applications_config_cache,
)
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationChannelImmutableError,
    GuildApplicationWaitlistRoleConflictError,
)
from data.guild_applications.mutations import update_server_application_config
from tests.data.guild_applications.cache.helpers import make_config, make_guild
from tests.data.guild_applications.config_mutations.helpers import NOW
from tests.data.helpers import await_kwargs


async def test_update_server_config_immutability_and_collision(monkeypatch: pytest.MonkeyPatch):
    guild = make_guild(guild_config_id=1, server_id=100)
    guild.open_channel_id = 501
    existing_cfg = make_config(server_id=100, landing_channel_id=None, guilds=[guild])

    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=existing_cfg))
    # Clone the guild so SQLAlchemy's bidirectional relationship does not steal it from existing_cfg.
    upsert_mock = AsyncMock(
        return_value=make_config(
            server_id=100,
            landing_channel_id=500,
            guilds=[clone_server_application_guild(guild=guild)],
        )
    )
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", upsert_mock)

    with pytest.raises(GuildApplicationChannelConflictError) as exc_info:
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=501)
    assert exc_info.value.conflicting_slot == "open_channel_id"

    saved = await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=500)
    assert saved.landing_channel_id == 500
    assert get_guild_applications_config_cache().peek_config(server_id=100) is not None

    # Bound landing channel cannot be changed or cleared, but setting the same ID is a no-op.
    bound_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=bound_cfg))
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=502)
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=None)
    assert (await update_server_application_config(server_id=100, curr_time=NOW, landing_channel_id=500)).server_id


async def test_waitlist_v2_server_channel_and_role_conflicts(monkeypatch: pytest.MonkeyPatch):
    guild = make_guild(guild_config_id=1, server_id=100, role_ids=(901,))
    guild.open_channel_id = 601
    cfg = make_config(server_id=100, landing_channel_id=500, waitlist_status_channel_id=510, guilds=[guild])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))

    # waitlist_status_channel_id is immutable once bound.
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_status_channel_id=511)
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_status_channel_id=None)

    # Landing vs waitlist_status_channel_id collision rejects.
    # Clone the guild so SQLAlchemy's bidirectional relationship does not steal it from cfg.
    unbound_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=None,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=unbound_cfg))
    with pytest.raises(GuildApplicationChannelConflictError) as exc_same:
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_status_channel_id=500)
    assert exc_same.value.conflicting_slot == "landing_channel_id"

    # Server waitlist_status_channel_id colliding with guild open_channel_id rejects.
    with pytest.raises(GuildApplicationChannelConflictError) as exc_guild:
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_status_channel_id=601)
    assert exc_guild.value.conflicting_slot == "open_channel_id"

    # Message ID without channel rejects.
    with pytest.raises(ValueError, match="requires waitlist_status_channel_id"):
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_status_message_id=999)

    # Server waitlist_role_id overlapping any guild role rejects.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    with pytest.raises(GuildApplicationWaitlistRoleConflictError) as exc_srv_role:
        await update_server_application_config(server_id=100, curr_time=NOW, waitlist_role_id=901)
    assert exc_srv_role.value.role_id == 901

    # Collision when landing_channel_id is newly bound to an already-bound waitlist_status_channel_id attributes
    # target_slot to landing_channel_id.
    only_status_cfg = make_config(
        server_id=100,
        landing_channel_id=None,
        waitlist_status_channel_id=510,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=only_status_cfg))
    with pytest.raises(GuildApplicationChannelConflictError) as exc_attr:
        await update_server_application_config(
            server_id=100,
            curr_time=NOW,
            landing_channel_id=510,
            waitlist_status_channel_id=510,
        )
    assert exc_attr.value.target_slot == "landing_channel_id"
    assert exc_attr.value.conflicting_slot == "waitlist_status_channel_id"

    # Happy path: bind waitlist_status_channel_id, message ID, and waitlist_role_id, then reassign and clear role.
    empty_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=None,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    saved_v2_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=888,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    upsert_mock = AsyncMock(return_value=saved_v2_cfg)
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=empty_cfg))
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", upsert_mock)
    saved_v2 = await update_server_application_config(
        server_id=100,
        curr_time=NOW,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=888,
    )
    assert saved_v2.waitlist_status_channel_id == 510
    assert saved_v2.waitlist_status_message_id == 610
    assert saved_v2.waitlist_role_id == 888
    assert await_kwargs(upsert_mock)["waitlist_status_channel_id"] == 510
    assert await_kwargs(upsert_mock)["waitlist_status_message_id"] == 610
    assert await_kwargs(upsert_mock)["waitlist_role_id"] == 888

    # Reassigning waitlist_role_id in place is permitted on an existing config.
    reassigned_role_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=889,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    upsert_mock.return_value = reassigned_role_cfg
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=saved_v2_cfg))
    reassigned = await update_server_application_config(server_id=100, curr_time=NOW, waitlist_role_id=889)
    assert reassigned.waitlist_role_id == 889
    assert await_kwargs(upsert_mock)["waitlist_role_id"] == 889

    # Clearing waitlist_role_id is permitted on an existing config.
    cleared_role_cfg = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        waitlist_status_message_id=610,
        waitlist_role_id=None,
        guilds=[clone_server_application_guild(guild=guild)],
    )
    upsert_mock.return_value = cleared_role_cfg
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=reassigned_role_cfg))
    cleared = await update_server_application_config(server_id=100, curr_time=NOW, waitlist_role_id=None)
    assert cleared.waitlist_role_id is None
    assert await_kwargs(upsert_mock)["waitlist_role_id"] is None
