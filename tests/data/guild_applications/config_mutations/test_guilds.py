"""Unit tests for guild registration and settings-update mutations."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from data.classicrank import executors as classicrank_executors
from data.common.errors import DuplicateRecordError
from data.guild_applications import executors, mutation_executors
from data.guild_applications.cache.config import clone_server_application_guild
from data.guild_applications.errors import (
    GuildApplicationChannelConflictError,
    GuildApplicationChannelImmutableError,
    GuildApplicationsGuildCapacityError,
)
from data.guild_applications.mutations import (
    register_application_guild,
    update_application_guild,
)
from domain.classicrank.models import ClassicRankGuildRosterMember
from domain.guild_applications.constants import GUILD_APPLICATIONS_MAX_GUILDS
from tests.data.guild_applications.cache.helpers import make_config, make_guild
from tests.data.guild_applications.config_mutations.helpers import NOW, make_cr_guild
from tests.data.helpers import FakePGError, await_kwargs


async def test_register_guild_enforces_cap_uniqueness_and_empty_roster_safety(monkeypatch: pytest.MonkeyPatch):
    existing_guild = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="hive", guild_name="Hive")
    existing_guild.sort_order = 0
    existing_cfg = make_config(server_id=100, guilds=[existing_guild])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=existing_cfg))

    with pytest.raises(DuplicateRecordError, match="already registered"):
        await register_application_guild(server_id=100, guild=make_cr_guild(name="hive"), curr_time=NOW)

    full_guilds = [
        make_guild(guild_config_id=idx, server_id=100, normalized_guild_name=f"g{idx}", guild_name=f"G{idx}")
        for idx in range(1, GUILD_APPLICATIONS_MAX_GUILDS + 1)
    ]
    monkeypatch.setattr(
        executors,
        "select_application_config",
        AsyncMock(return_value=make_config(server_id=100, guilds=full_guilds)),
    )
    with pytest.raises(GuildApplicationsGuildCapacityError):
        await register_application_guild(server_id=100, guild=make_cr_guild(name="Extra"), curr_time=NOW)

    # Empty roster must not call replace_classicrank_guild_roster_members.
    new_guild = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    reloaded = make_config(
        server_id=100,
        guilds=[clone_server_application_guild(guild=existing_guild), clone_server_application_guild(guild=new_guild)],
    )
    monkeypatch.setattr(
        executors,
        "select_application_config",
        AsyncMock(side_effect=[existing_cfg, reloaded]),
    )
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())
    upsert_cr = AsyncMock()
    replace_roster = AsyncMock()
    monkeypatch.setattr(classicrank_executors, "upsert_classicrank_guild_row", upsert_cr)
    monkeypatch.setattr(classicrank_executors, "replace_classicrank_guild_roster_members", replace_roster)
    monkeypatch.setattr(mutation_executors, "insert_application_guild_row", AsyncMock(return_value=new_guild))

    result = await register_application_guild(server_id=100, guild=make_cr_guild(name="Alpha"), curr_time=NOW)
    assert result.guild.id == 2
    upsert_cr.assert_awaited_once()
    replace_roster.assert_not_awaited()

    # Non-empty roster replaces roster members.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[existing_cfg, reloaded]))
    await register_application_guild(
        server_id=100,
        guild=make_cr_guild(
            name="Alpha",
            roster=(ClassicRankGuildRosterMember(name="Lumi", world="windia", level=50),),
        ),
        curr_time=NOW,
    )
    replace_roster.assert_awaited_once()


async def test_update_guild_channel_matrix_immutability_and_min_level_clearing(monkeypatch: pytest.MonkeyPatch):
    g1 = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="hive", guild_name="Hive")
    g1.open_channel_id = 601
    g1.archive_channel_id = 603
    g1.require_character = True
    g1.min_character_level = 70
    g2 = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    g2.open_channel_id = 701
    g2.archive_channel_id = 603
    cfg = make_config(server_id=100, landing_channel_id=500, waitlist_status_channel_id=510, guilds=[g1, g2])

    # Shared archive channel across guilds is permitted.
    g3 = make_guild(guild_config_id=3, server_id=100, normalized_guild_name="beta", guild_name="Beta")
    cfg_with_g3 = make_config(
        server_id=100,
        landing_channel_id=500,
        waitlist_status_channel_id=510,
        guilds=[
            clone_server_application_guild(guild=g1),
            clone_server_application_guild(guild=g2),
            clone_server_application_guild(guild=g3),
        ],
    )
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg_with_g3, cfg_with_g3]))
    update_row = AsyncMock(return_value=g3)
    monkeypatch.setattr(mutation_executors, "update_application_guild_row", update_row)
    monkeypatch.setattr(mutation_executors, "upsert_server_application_config_row", AsyncMock())
    assert await update_application_guild(server_id=100, guild_config_id=3, curr_time=NOW, archive_channel_id=603)

    # Disabling require_character auto-clears min_character_level.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(side_effect=[cfg, cfg]))
    await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, require_character=False)
    assert await_kwargs(update_row)["values"]["min_character_level"] is None

    # Collisions with landing, waitlist status, sibling slot, and other guild's open channel all reject.
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))
    with pytest.raises(GuildApplicationChannelConflictError) as exc_landing:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=500)
    assert exc_landing.value.conflicting_slot == "landing_channel_id"

    with pytest.raises(GuildApplicationChannelConflictError) as exc_vs_status:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=510)
    assert exc_vs_status.value.conflicting_slot == "waitlist_status_channel_id"

    with pytest.raises(GuildApplicationChannelConflictError) as exc_sibling:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=601)
    assert exc_sibling.value.conflicting_guild_config_id == 1

    with pytest.raises(GuildApplicationChannelConflictError) as exc_cross:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=701)
    assert exc_cross.value.conflicting_guild_config_id == 2

    # Immutable slot cannot be reassigned or cleared.
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, open_channel_id=999)
    with pytest.raises(GuildApplicationChannelImmutableError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, open_channel_id=None)

    # DB unique constraint fallback translates to GuildApplicationChannelConflictError.
    monkeypatch.setattr(
        mutation_executors,
        "update_application_guild_row",
        AsyncMock(
            side_effect=IntegrityError(
                "stmt",
                {},
                FakePGError(sqlstate="23505", constraint_name="uq_app_guilds_server_waitlist_channel"),
            )
        ),
    )
    with pytest.raises(GuildApplicationChannelConflictError) as exc_db:
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, waitlist_channel_id=888)
    assert exc_db.value.target_slot == "waitlist_channel_id" and exc_db.value.channel_id == 888


async def test_update_guild_missing_row_and_channel_edge_cases(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=None))
    assert await update_application_guild(server_id=100, guild_config_id=99, curr_time=NOW, is_paused=True) is None

    g1 = make_guild(guild_config_id=1, server_id=100, normalized_guild_name="zeta", guild_name="Zeta")
    g1.open_channel_id = 601
    g1.require_character = False
    g2 = make_guild(guild_config_id=2, server_id=100, normalized_guild_name="alpha", guild_name="Alpha")
    g2.open_channel_id = 701
    cfg = make_config(server_id=100, landing_channel_id=500, guilds=[g1, g2])
    monkeypatch.setattr(executors, "select_application_config", AsyncMock(return_value=cfg))

    # Same-call intra-guild duplicate channels and archive vs other guild's open channel reject.
    with pytest.raises(GuildApplicationChannelConflictError):
        await update_application_guild(
            server_id=100,
            guild_config_id=1,
            curr_time=NOW,
            waitlist_channel_id=800,
            threads_parent_channel_id=800,
        )
    with pytest.raises(GuildApplicationChannelConflictError):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, archive_channel_id=701)

    # Setting min_character_level while existing require_character is False rejects.
    with pytest.raises(ValueError, match="min_character_level cannot be set"):
        await update_application_guild(server_id=100, guild_config_id=1, curr_time=NOW, min_character_level=50)
